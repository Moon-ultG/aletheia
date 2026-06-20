// Project Aletheia -- Go ingestion gateway.
//
// Responsibilities:
//   1. Accept new conversation turns over HTTP (POST /ingest).
//   2. Append them to a per-session active window held in Redis.
//   3. After every append, check the window's total byte length.
//   4. If it exceeds ALETHEIA_BYTE_THRESHOLD, evict the oldest blocks and
//      hand them off to the Python/SpaCy compression service, which
//      archives them to Postgres and prepends a dense summary back onto
//      the Redis window on our behalf.
//   5. Serve the current active window back to callers (GET /window/{id}).
package main

import (
	"context"
	"encoding/json"
	"log"
	"net/http"
	"os"
	"strconv"
	"time"
)

type Server struct {
	store         *RedisStore
	compressor    *CompressorClient
	byteThreshold int
	targetRatio   float64
}

type ingestRequest struct {
	SessionID string `json:"session_id"`
	Role      string `json:"role"`
	Text      string `json:"text"`
}

type ingestResponse struct {
	SessionID        string `json:"session_id"`
	WindowBytes       int    `json:"window_bytes_after_ingest"`
	ThresholdBytes    int    `json:"threshold_bytes"`
	CompressionFired  bool   `json:"compression_fired"`
	BlocksEvicted     int    `json:"blocks_evicted,omitempty"`
	CompressionRunID  string `json:"compression_run_id,omitempty"`
}

func (s *Server) handleIngest(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}

	var req ingestRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		http.Error(w, "invalid JSON body", http.StatusBadRequest)
		return
	}
	if req.SessionID == "" || req.Text == "" {
		http.Error(w, "session_id and text are required", http.StatusBadRequest)
		return
	}
	if req.Role == "" {
		req.Role = "user"
	}

	ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
	defer cancel()

	seq, err := s.store.NextSeq(ctx, req.SessionID)
	if err != nil {
		log.Printf("NextSeq error: %v", err)
		http.Error(w, "internal error", http.StatusInternalServerError)
		return
	}

	block := Block{Seq: seq, Role: req.Role, Text: req.Text}
	if err := s.store.AppendBlock(ctx, req.SessionID, block); err != nil {
		log.Printf("AppendBlock error: %v", err)
		http.Error(w, "internal error", http.StatusInternalServerError)
		return
	}

	resp := ingestResponse{
		SessionID:      req.SessionID,
		ThresholdBytes: s.byteThreshold,
	}

	// --- Threshold check: the core "monitors active chat volume in real
	// time and enforces a strict byte-length threshold" requirement. ---
	allBlocks, err := s.store.AllBlocks(ctx, req.SessionID)
	if err != nil {
		log.Printf("AllBlocks error: %v", err)
		http.Error(w, "internal error", http.StatusInternalServerError)
		return
	}
	currentBytes := 0
	for _, b := range allBlocks {
		currentBytes += b.byteLen()
	}
	resp.WindowBytes = currentBytes

	if currentBytes > s.byteThreshold {
		evictCount := chooseEvictionCount(allBlocks, s.byteThreshold, s.targetRatio)
		if evictCount > 0 {
			evicted, err := s.store.EvictOldest(ctx, req.SessionID, evictCount)
			if err != nil {
				log.Printf("EvictOldest error: %v", err)
				http.Error(w, "internal error during eviction", http.StatusInternalServerError)
				return
			}
			if len(evicted) > 0 {
				compResp, err := s.compressor.Compress(req.SessionID, evicted)
				if err != nil {
					// Eviction already happened; log loudly so this is visible
					// in an audit/monitoring context, but don't fail the
					// caller's ingest request over a downstream hiccup.
					log.Printf("compression call failed for session %s: %v", req.SessionID, err)
				} else {
					resp.CompressionFired = true
					resp.BlocksEvicted = compResp.BlocksEvicted
					resp.CompressionRunID = compResp.CompressionRunID
					windowAfter, werr := s.store.WindowByteLength(ctx, req.SessionID)
					if werr == nil {
						resp.WindowBytes = windowAfter
					}
				}
			}
		}
	}

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(resp)
}

func (s *Server) handleGetWindow(w http.ResponseWriter, r *http.Request) {
	sessionID := r.URL.Query().Get("session_id")
	if sessionID == "" {
		http.Error(w, "session_id query param required", http.StatusBadRequest)
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
	defer cancel()

	blocks, err := s.store.AllBlocks(ctx, sessionID)
	if err != nil {
		http.Error(w, "internal error", http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(map[string]any{
		"session_id": sessionID,
		"blocks":     blocks,
	})
}

func (s *Server) handleHealthz(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), 2*time.Second)
	defer cancel()
	if err := s.store.Ping(ctx); err != nil {
		http.Error(w, "redis unreachable: "+err.Error(), http.StatusServiceUnavailable)
		return
	}
	w.Write([]byte(`{"status":"ok"}`))
}

func getenv(key, fallback string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return fallback
}

func main() {
	redisAddr := getenv("REDIS_ADDR", "localhost:6379")
	compressorURL := getenv("COMPRESSOR_URL", "http://localhost:5001")
	thresholdStr := getenv("ALETHEIA_BYTE_THRESHOLD", "4000")
	port := getenv("PORT", "8080")

	threshold, err := strconv.Atoi(thresholdStr)
	if err != nil {
		log.Fatalf("invalid ALETHEIA_BYTE_THRESHOLD %q: %v", thresholdStr, err)
	}

	store := NewRedisStore(redisAddr)
	if err := store.Ping(context.Background()); err != nil {
		log.Printf("warning: could not reach redis at startup: %v", err)
	}

	server := &Server{
		store:         store,
		compressor:    NewCompressorClient(compressorURL),
		byteThreshold: threshold,
		targetRatio:   0.5, // evict down to 50% of threshold each time
	}

	mux := http.NewServeMux()
	mux.HandleFunc("/ingest", server.handleIngest)
	mux.HandleFunc("/window", server.handleGetWindow)
	mux.HandleFunc("/healthz", server.handleHealthz)

	log.Printf("Aletheia gateway listening on :%s (threshold=%d bytes, compressor=%s)",
		port, threshold, compressorURL)
	if err := http.ListenAndServe(":"+port, mux); err != nil {
		log.Fatal(err)
	}
}
