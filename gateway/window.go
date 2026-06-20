package main

import (
	"context"
	"encoding/json"
	"fmt"
	"time"

	"github.com/redis/go-redis/v9"
)

// Block is a single turn in the conversation. "Seq" is a monotonically
// increasing position within the session, used for ordering and for the
// Postgres audit trail.
type Block struct {
	Seq  int64  `json:"seq"`
	Role string `json:"role"`
	Text string `json:"text"`
	Type string `json:"type,omitempty"` // "compressed_summary" for injected summaries
}

func (b Block) byteLen() int {
	return len(b.Text)
}

// windowKey is the Redis key for a session's active (hot) window list.
// We store it as a Redis LIST of JSON-encoded Block entries, oldest first.
func windowKey(sessionID string) string {
	return fmt.Sprintf("aletheia:window:%s", sessionID)
}

// seqKey tracks the next sequence number to assign for a session.
func seqKey(sessionID string) string {
	return fmt.Sprintf("aletheia:seq:%s", sessionID)
}

type RedisStore struct {
	client *redis.Client
}

func NewRedisStore(addr string) *RedisStore {
	return &RedisStore{
		client: redis.NewClient(&redis.Options{
			Addr:         addr,
			DialTimeout:  2 * time.Second,
			ReadTimeout:  2 * time.Second,
			WriteTimeout: 2 * time.Second,
		}),
	}
}

func (s *RedisStore) Ping(ctx context.Context) error {
	return s.client.Ping(ctx).Err()
}

// NextSeq atomically increments and returns the next block sequence number
// for a session.
func (s *RedisStore) NextSeq(ctx context.Context, sessionID string) (int64, error) {
	return s.client.Incr(ctx, seqKey(sessionID)).Result()
}

// AppendBlock pushes a new block onto the tail (newest end) of the active window.
func (s *RedisStore) AppendBlock(ctx context.Context, sessionID string, b Block) error {
	payload, err := json.Marshal(b)
	if err != nil {
		return err
	}
	return s.client.RPush(ctx, windowKey(sessionID), payload).Err()
}

// AllBlocks returns every block currently in the active window, oldest first.
func (s *RedisStore) AllBlocks(ctx context.Context, sessionID string) ([]Block, error) {
	raw, err := s.client.LRange(ctx, windowKey(sessionID), 0, -1).Result()
	if err != nil {
		return nil, err
	}
	blocks := make([]Block, 0, len(raw))
	for _, r := range raw {
		var b Block
		if err := json.Unmarshal([]byte(r), &b); err != nil {
			continue // skip malformed entries rather than failing the whole read
		}
		blocks = append(blocks, b)
	}
	return blocks, nil
}

// WindowByteLength sums the byte length of all text currently held in the
// active window. This is the value checked against the eviction threshold.
func (s *RedisStore) WindowByteLength(ctx context.Context, sessionID string) (int, error) {
	blocks, err := s.AllBlocks(ctx, sessionID)
	if err != nil {
		return 0, err
	}
	total := 0
	for _, b := range blocks {
		total += b.byteLen()
	}
	return total, nil
}

// EvictOldest removes the oldest n blocks from the active window (LPOP n times)
// and returns them, oldest first, for the caller to send to the compressor.
func (s *RedisStore) EvictOldest(ctx context.Context, sessionID string, n int) ([]Block, error) {
	evicted := make([]Block, 0, n)
	for i := 0; i < n; i++ {
		raw, err := s.client.LPop(ctx, windowKey(sessionID)).Result()
		if err == redis.Nil {
			break // window emptied out before we evicted n blocks
		}
		if err != nil {
			return evicted, err
		}
		var b Block
		if err := json.Unmarshal([]byte(raw), &b); err != nil {
			continue
		}
		evicted = append(evicted, b)
	}
	return evicted, nil
}
