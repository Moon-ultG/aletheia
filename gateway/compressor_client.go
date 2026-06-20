package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"time"
)

type CompressorClient struct {
	baseURL string
	http    *http.Client
}

func NewCompressorClient(baseURL string) *CompressorClient {
	return &CompressorClient{
		baseURL: baseURL,
		http:    &http.Client{Timeout: 10 * time.Second},
	}
}

type compressRequest struct {
	SessionID string  `json:"session_id"`
	Blocks    []Block `json:"blocks"`
}

type CompressResponse struct {
	SessionID         string         `json:"session_id"`
	CompressionRunID  string         `json:"compression_run_id"`
	BlocksEvicted      int            `json:"blocks_evicted"`
	SummaryText        string         `json:"summary_text"`
	Stats              map[string]any `json:"stats"`
}

// Compress sends evicted blocks to the Python/SpaCy service. The service
// itself is responsible for archiving to Postgres and prepending the
// resulting summary back onto the Redis active window -- the gateway just
// needs to know the call succeeded.
func (c *CompressorClient) Compress(sessionID string, blocks []Block) (*CompressResponse, error) {
	body, err := json.Marshal(compressRequest{SessionID: sessionID, Blocks: blocks})
	if err != nil {
		return nil, err
	}

	resp, err := c.http.Post(c.baseURL+"/compress", "application/json", bytes.NewReader(body))
	if err != nil {
		return nil, fmt.Errorf("compressor request failed: %w", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("compressor returned status %d", resp.StatusCode)
	}

	var out CompressResponse
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return nil, fmt.Errorf("decoding compressor response: %w", err)
	}
	return &out, nil
}
