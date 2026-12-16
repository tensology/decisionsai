// ax_table.go — cross-platform Accessibility table sanitization, top-layer ordering,
// password value scrubbing, and stale_target verification (kept in parity with Python distr/core/ax_elements.py).
package main

import (
	"fmt"
	"sort"
	"strings"
	"unicode"
)

const (
	maxPromptElements = 150
	maxWireElements   = 400
	maxAXTextLen      = 200
)

func cleanAXText(raw string) string {
	if raw == "" {
		return ""
	}
	var b strings.Builder
	b.Grow(len(raw))
	for _, r := range raw {
		if unicode.Is(unicode.Cf, r) {
			// Drop zero-width / format characters without inserting spaces ("Se\u200bnd" -> "Send")
			continue
		}
		if unicode.IsPrint(r) {
			b.WriteRune(r)
		} else {
			b.WriteByte(' ')
		}
	}
	fields := strings.Fields(b.String())
	joined := strings.Join(fields, " ")
	runes := []rune(joined)
	if len(runes) > maxAXTextLen {
		return string(runes[:maxAXTextLen])
	}
	return joined
}

func friendlyAXRole(raw string) string {
	r := strings.TrimSpace(raw)
	if len(r) > 2 && strings.EqualFold(r[:2], "AX") {
		r = r[2:]
	}
	r = strings.ToLower(r)
	if r == "" {
		return "element"
	}
	return r
}

func isSecureElement(role string, row map[string]any) bool {
	lr := strings.ToLower(strings.TrimSpace(role))
	if strings.Contains(lr, "secure") || strings.Contains(lr, "password") {
		return true
	}
	for _, k := range []string{"title", "label", "name", "placeholder"} {
		if s, ok := row[k].(string); ok {
			ls := strings.ToLower(s)
			if strings.Contains(ls, "password") || strings.Contains(ls, "passcode") || strings.Contains(ls, "passphrase") {
				return true
			}
		}
	}
	return false
}

func layerRank(layer string) int {
	switch strings.ToLower(strings.TrimSpace(layer)) {
	case "menu":
		return 0
	case "popover":
		return 1
	case "sheet":
		return 2
	case "dialog":
		return 3
	default:
		return 10
	}
}

func axInt(v any) (int, bool) {
	switch val := v.(type) {
	case int:
		return val, true
	case int64:
		return int(val), true
	case float64:
		return int(val), true
	default:
		return 0, false
	}
}

func extractRect(m map[string]any) (int, int, int, int, bool) {
	src := m
	if sub, ok := m["rect"].(map[string]any); ok {
		src = sub
	}
	x, ok1 := axInt(src["x"])
	y, ok2 := axInt(src["y"])
	w, ok3 := axInt(src["w"])
	h, ok4 := axInt(src["h"])
	if !ok1 || !ok2 || !ok3 || !ok4 || w <= 0 || h <= 0 {
		return 0, 0, 0, 0, false
	}
	return x, y, w, h, true
}

func primaryElementName(m map[string]any) string {
	for _, k := range []string{"title", "label", "name", "placeholder", "help"} {
		if s, ok := m[k].(string); ok && s != "" {
			return cleanAXText(s)
		}
	}
	return ""
}

// normalizeAXTable cleans labels, strips password values, drops off-frame items
// (when frameW/frameH > 0), orders top-layer modals/menus first, and assigns 0-based `id` and 1-based `n`.
func normalizeAXTable(raw []map[string]any, frameW, frameH int) []map[string]any {
	if len(raw) > maxWireElements {
		raw = raw[:maxWireElements]
	}
	type rankedRow struct {
		prio int
		idx  int
		row  map[string]any
	}
	rows := make([]rankedRow, 0, len(raw))
	textKeys := []string{"title", "label", "name", "placeholder", "value", "help", "ancestor", "dialog"}

	for idx, item := range raw {
		roleRaw, _ := item["role"].(string)
		if roleRaw == "" {
			roleRaw, _ = item["control_type"].(string)
		}
		role := cleanAXText(roleRaw)
		if role == "" {
			continue
		}
		x, y, w, h, ok := extractRect(item)
		if !ok {
			continue
		}
		if frameW > 0 && frameH > 0 {
			cx, cy := x+w/2, y+h/2
			if cx < 0 || cx >= frameW || cy < 0 || cy >= frameH {
				continue
			}
		}
		clean := map[string]any{
			"role":         role,
			"control_type": role,
			"x":            x,
			"y":            y,
			"w":            w,
			"h":            h,
			"rect":         map[string]any{"x": x, "y": y, "w": w, "h": h},
			"enabled":      true,
		}
		if en, ok := item["enabled"].(bool); ok && !en {
			clean["enabled"] = false
		}
		for _, k := range textKeys {
			if s, ok := item[k].(string); ok {
				if cs := cleanAXText(s); cs != "" {
					clean[k] = cs
				}
			}
		}
		if isSecureElement(role, clean) {
			delete(clean, "value")
		}
		layer, _ := item["layer"].(string)
		layer = strings.ToLower(strings.TrimSpace(layer))
		prio := 10
		if layer == "menu" || layer == "popover" || layer == "sheet" || layer == "dialog" {
			clean["layer"] = layer
			prio = layerRank(layer)
		} else if _, hasDialog := clean["dialog"]; hasDialog {
			clean["layer"] = "dialog"
			prio = layerRank("dialog")
		}
		enabledPenalty := 0
		if clean["enabled"] == false {
			enabledPenalty = 1
		}
		rows = append(rows, rankedRow{prio: prio*2 + enabledPenalty, idx: idx, row: clean})
	}

	sort.SliceStable(rows, func(i, j int) bool {
		if rows[i].prio != rows[j].prio {
			return rows[i].prio < rows[j].prio
		}
		return rows[i].idx < rows[j].idx
	})

	if len(rows) > maxPromptElements {
		rows = rows[:maxPromptElements]
	}
	out := make([]map[string]any, len(rows))
	for i, r := range rows {
		r.row["id"] = i
		r.row["n"] = i + 1
		out[i] = r.row
	}
	return out
}

func absInt(v int) int {
	if v < 0 {
		return -v
	}
	return v
}

// verifyElementNotStale compares a cached element against a freshly re-read element right before acting.
func verifyElementNotStale(cached, live map[string]any, tolerancePx int) error {
	if live == nil {
		return fmt.Errorf("stale_target: element disappeared before action")
	}
	cRoleRaw, _ := cached["role"].(string)
	if cRoleRaw == "" {
		cRoleRaw, _ = cached["control_type"].(string)
	}
	lRoleRaw, _ := live["role"].(string)
	if lRoleRaw == "" {
		lRoleRaw, _ = live["control_type"].(string)
	}
	if friendlyAXRole(cRoleRaw) != friendlyAXRole(lRoleRaw) {
		return fmt.Errorf("stale_target: role changed from %q to %q", friendlyAXRole(cRoleRaw), friendlyAXRole(lRoleRaw))
	}

	cName := strings.ToLower(primaryElementName(cached))
	lName := strings.ToLower(primaryElementName(live))
	if cName != "" && lName != "" && cName != lName {
		return fmt.Errorf("stale_target: label changed from %q to %q", cName, lName)
	}

	cx0, cy0, cw0, ch0, ok0 := extractRect(cached)
	lx0, ly0, lw0, lh0, ok1 := extractRect(live)
	if !ok0 || !ok1 {
		return fmt.Errorf("stale_target: invalid element bounds")
	}
	oldCX, oldCY := cx0+cw0/2, cy0+ch0/2
	newCX, newCY := lx0+lw0/2, ly0+lh0/2
	if absInt(oldCX-newCX) > tolerancePx || absInt(oldCY-newCY) > tolerancePx {
		return fmt.Errorf("stale_target: element moved from (%d,%d) to (%d,%d)", oldCX, oldCY, newCX, newCY)
	}
	return nil
}
