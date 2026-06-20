package main

import "testing"

func makeBlocks(byteLens ...int) []Block {
	blocks := make([]Block, len(byteLens))
	for i, n := range byteLens {
		blocks[i] = Block{Seq: int64(i), Role: "user", Text: makeText(n)}
	}
	return blocks
}

func makeText(n int) string {
	b := make([]byte, n)
	for i := range b {
		b[i] = 'x'
	}
	return string(b)
}

func TestChooseEvictionCount_UnderThreshold(t *testing.T) {
	blocks := makeBlocks(100, 100, 100) // total 300
	got := chooseEvictionCount(blocks, 1000, 0.5)
	if got != 0 {
		t.Fatalf("expected 0 evictions under threshold, got %d", got)
	}
}

func TestChooseEvictionCount_OverThreshold(t *testing.T) {
	// total = 1000, threshold = 500 -> target = 250 (50%)
	blocks := makeBlocks(300, 300, 200, 200) // total 1000
	got := chooseEvictionCount(blocks, 500, 0.5)
	if got <= 0 {
		t.Fatalf("expected at least 1 eviction over threshold, got %d", got)
	}
	// Verify the running total after evicting `got` blocks is <= target (250)
	remaining := 0
	for i := got; i < len(blocks); i++ {
		remaining += blocks[i].byteLen()
	}
	if remaining > 250 {
		t.Fatalf("after evicting %d blocks, remaining=%d still above target=250", got, remaining)
	}
}

func TestChooseEvictionCount_SingleBlockNeverEvicted(t *testing.T) {
	// A single huge block has nothing safe to evict without emptying the
	// window entirely, so it should be left alone even over threshold.
	blocks := makeBlocks(10000)
	got := chooseEvictionCount(blocks, 100, 0.5)
	if got != 0 {
		t.Fatalf("expected 0 evictions for a single-block window, got %d", got)
	}
}

func TestChooseEvictionCount_EmptyWindow(t *testing.T) {
	got := chooseEvictionCount(nil, 1000, 0.5)
	if got != 0 {
		t.Fatalf("expected 0 for empty window, got %d", got)
	}
}

func TestChooseEvictionCount_TwoBlocksOverThreshold(t *testing.T) {
	// Exactly 2 blocks, total over threshold -> should evict exactly the
	// oldest 1, keeping the newest, even if that alone doesn't reach target.
	blocks := makeBlocks(900, 900) // total 1800
	got := chooseEvictionCount(blocks, 1000, 0.5)
	if got != 1 {
		t.Fatalf("expected exactly 1 eviction for a 2-block over-threshold window, got %d", got)
	}
}

func TestChooseEvictionCount_AlwaysEvictsAtLeastOneWhenOverAndMultipleBlocks(t *testing.T) {
	// Many tiny blocks pushing just over threshold.
	blocks := makeBlocks(1, 1, 1, 1, 1, 1, 1, 1, 1, 1) // total 10
	got := chooseEvictionCount(blocks, 5, 0.5) // threshold=5, target=2
	if got == 0 {
		t.Fatalf("expected forward progress (>=1 eviction), got 0")
	}
}
