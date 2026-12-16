// element_cache.go — shared element cache for desktop tools (all platforms)
package main

import "sync"

// elementCache stores the last accessibility tree snapshot so click_element
// and act_element_background can reference elements by ID and verify table_id
// and stale_target bounds before acting.
var elementCache struct {
	mu       sync.Mutex
	tableID  string
	pid      int
	seq      int
	elements []map[string]any
}
