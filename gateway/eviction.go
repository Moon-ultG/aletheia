package main

// chooseEvictionCount decides how many of the oldest blocks to evict once
// the active window crosses byteThreshold. We evict enough blocks to bring
// the window back down to targetRatio of the threshold (default 50%), so
// we don't immediately re-trigger eviction on the very next message.
//
// We always keep at least one block (the most recent) in the window, even
// if that means staying over threshold -- a single-block window has
// nothing safe to evict. We otherwise guarantee forward progress: if more
// than one block exists and we're over threshold, at least one is evicted.
func chooseEvictionCount(blocks []Block, byteThreshold int, targetRatio float64) int {
	if len(blocks) <= 1 {
		return 0 // nothing safe to evict without emptying the window entirely
	}
	currentTotal := 0
	for _, b := range blocks {
		currentTotal += b.byteLen()
	}

	target := int(float64(byteThreshold) * targetRatio)
	if currentTotal <= target {
		return 0
	}

	runningTotal := currentTotal
	count := 0
	for i := 0; i < len(blocks)-1 && runningTotal > target; i++ { // keep >=1 block
		runningTotal -= blocks[i].byteLen()
		count++
	}
	if count == 0 && currentTotal > byteThreshold {
		count = 1 // guarantee forward progress when strictly over threshold
	}
	return count
}
