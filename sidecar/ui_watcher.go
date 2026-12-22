// ui_watcher.go — Event-driven UI / AX / clipboard generation tracker & condition awaiter (Phase 3 / WS-5)
package main

import (
	"crypto/sha256"
	"encoding/hex"
	"sync"
	"time"
)

type uiEventState struct {
	mu            sync.Mutex
	cond          *sync.Cond
	uiGen         uint64
	clipboardGen  uint64
	clipboardHash string
	lastMutTool   string
	lastMutAt     time.Time
	cachedTreeAt  time.Time
	cachedTreeGen uint64
}

var uiWatcher = func() *uiEventState {
	s := &uiEventState{}
	s.cond = sync.NewCond(&s.mu)
	return s
}()

var mutatingToolSet = map[string]struct{}{
	"click_element":          {},
	"act_element_background": {},
	"click_at":               {},
	"double_click_at":        {},
	"right_click_at":         {},
	"type_text":              {},
	"type_clipboard":         {},
	"press_keys":             {},
	"set_clipboard":          {},
	"focus_window":           {},
	"launch_app":             {},
	"set_window_bounds":      {},
	"window_action":          {},
	"switch_space":           {},
	"move_window_to_space":   {},
	"drag_to":                {},
	"scroll":                 {},
}

func notifyUIWatcherAfterTool(toolName string) {
	if _, isMut := mutatingToolSet[toolName]; !isMut {
		return
	}
	uiWatcher.mu.Lock()
	uiWatcher.uiGen++
	if toolName == "set_clipboard" || toolName == "type_clipboard" {
		uiWatcher.clipboardGen++
		uiWatcher.clipboardHash = ""
	}
	uiWatcher.lastMutTool = toolName
	uiWatcher.lastMutAt = time.Now()
	uiWatcher.cond.Broadcast()
	uiWatcher.mu.Unlock()
}

func markAXTreeCached() {
	uiWatcher.mu.Lock()
	uiWatcher.cachedTreeAt = time.Now()
	uiWatcher.cachedTreeGen = uiWatcher.uiGen
	uiWatcher.mu.Unlock()
}

func sampleClipboardDigest() string {
	res, err := handleGetClipboard(nil)
	if err != nil {
		return ""
	}
	m, ok := res.(map[string]any)
	if !ok {
		return ""
	}
	content, _ := m["content"].(string)
	sum := sha256.Sum256([]byte(content))
	return hex.EncodeToString(sum[:8])
}

func getUIEventSnapshot() map[string]any {
	uiWatcher.mu.Lock()
	gen := uiWatcher.uiGen
	clipGen := uiWatcher.clipboardGen
	lastTool := uiWatcher.lastMutTool
	uiWatcher.mu.Unlock()

	elementCache.mu.Lock()
	cachedPID := elementCache.pid
	cachedCount := len(elementCache.elements)
	cachedTableID := elementCache.tableID
	elementCache.mu.Unlock()

	return map[string]any{
		"ui_gen":               gen,
		"clipboard_gen":        clipGen,
		"cached_ax_pid":        cachedPID,
		"cached_ax_elements":   cachedCount,
		"cached_ax_table_id":   cachedTableID,
		"last_mutating_tool":   lastTool,
	}
}

func handleGetUIState(params map[string]any) (any, error) {
	snap := getUIEventSnapshot()
	if includeClip, _ := params["include_clipboard_digest"].(bool); includeClip {
		snap["clipboard_digest"] = sampleClipboardDigest()
	}
	return snap, nil
}

// handleAwaitUICondition blocks on sync.Cond + lightweight 8ms probes until a
// clipboard change or UI generation bump occurs (replacing blind Python time.sleep waits).
func handleAwaitUICondition(params map[string]any) (any, error) {
	kind := stringOrDefault(params["kind"], "ui_change")
	timeoutMs := toInt(params["timeout_ms"])
	if timeoutMs <= 0 {
		timeoutMs = 350
	}
	if timeoutMs > 5000 {
		timeoutMs = 5000
	}
	start := time.Now()
	deadline := start.Add(time.Duration(timeoutMs) * time.Millisecond)

	switch kind {
	case "clipboard_change":
		prevDigest, _ := params["since_clipboard_digest"].(string)
		if prevDigest == "" {
			prevDigest = sampleClipboardDigest()
		}
		for {
			curr := sampleClipboardDigest()
			if curr != "" && curr != prevDigest {
				uiWatcher.mu.Lock()
				uiWatcher.clipboardGen++
				uiWatcher.clipboardHash = curr
				uiWatcher.cond.Broadcast()
				uiWatcher.mu.Unlock()
				return map[string]any{
					"satisfied":        true,
					"kind":             kind,
					"clipboard_digest": curr,
					"elapsed_ms":       float64(time.Since(start).Microseconds()) / 1000.0,
				}, nil
			}
			if time.Now().After(deadline) {
				return map[string]any{
					"satisfied":        false,
					"kind":             kind,
					"clipboard_digest": curr,
					"elapsed_ms":       float64(time.Since(start).Microseconds()) / 1000.0,
				}, nil
			}
			time.Sleep(6 * time.Millisecond)
		}

	default: // "ui_change" / "ui_settle"
		_, hasSince := params["since_ui_gen"]
		sinceGen := uint64(toInt(params["since_ui_gen"]))
		done := make(chan struct{})
		defer close(done)

		// Wake any cond.Wait() promptly when the deadline expires.
		go func() {
			timer := time.NewTimer(time.Until(deadline))
			defer timer.Stop()
			select {
			case <-timer.C:
				uiWatcher.mu.Lock()
				uiWatcher.cond.Broadcast()
				uiWatcher.mu.Unlock()
			case <-done:
			}
		}()

		uiWatcher.mu.Lock()
		if !hasSince {
			sinceGen = uiWatcher.uiGen
		}
		for uiWatcher.uiGen <= sinceGen && time.Now().Before(deadline) {
			uiWatcher.cond.Wait()
		}
		nowGen := uiWatcher.uiGen
		uiWatcher.mu.Unlock()

		return map[string]any{
			"satisfied":  nowGen > sinceGen,
			"kind":       kind,
			"ui_gen":     nowGen,
			"elapsed_ms": float64(time.Since(start).Microseconds()) / 1000.0,
		}, nil
	}
}

// handleGetCachedAXTree returns the in-memory AX snapshot in <0.2ms when ui_gen
// and max_age_ms match, refreshing via get_window_tree only on cache miss/invalidation.
func handleGetCachedAXTree(handlers map[string]ToolHandler, params map[string]any) (any, error) {
	maxAgeMs := toInt(params["max_age_ms"])
	if maxAgeMs <= 0 {
		maxAgeMs = 1500
	}
	reqPID := toInt(params["pid"])
	forceRefresh, _ := params["force_refresh"].(bool)

	if !forceRefresh {
		uiWatcher.mu.Lock()
		currGen := uiWatcher.uiGen
		treeGen := uiWatcher.cachedTreeGen
		treeAt := uiWatcher.cachedTreeAt
		uiWatcher.mu.Unlock()

		if !treeAt.IsZero() && currGen == treeGen && time.Since(treeAt) <= time.Duration(maxAgeMs)*time.Millisecond {
			elementCache.mu.Lock()
			cachedPID := elementCache.pid
			cachedTableID := elementCache.tableID
			elems := make([]map[string]any, len(elementCache.elements))
			copy(elems, elementCache.elements)
			elementCache.mu.Unlock()

			if len(elems) > 0 && (reqPID == 0 || reqPID == cachedPID) {
				return map[string]any{
					"pid":           cachedPID,
					"table_id":      cachedTableID,
					"element_count": len(elems),
					"elements":      elems,
					"cache_hit":     true,
					"ui_gen":        currGen,
				}, nil
			}
		}
	}

	treeHandler, ok := handlers["get_window_tree"]
	if !ok {
		return map[string]any{"elements": []any{}, "element_count": 0, "cache_hit": false}, nil
	}
	res, err := treeHandler(params)
	if err != nil {
		return nil, err
	}
	markAXTreeCached()
	if m, ok := res.(map[string]any); ok {
		m["cache_hit"] = false
	}
	return res, nil
}
