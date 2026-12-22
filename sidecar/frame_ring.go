// frame_ring.go — Native Go secure-field masking, 16x16 dirty-tile diffing, ROI crop, and shm frame ring metadata (Phase 3 / WS-5)
package main

import (
	"bytes"
	"encoding/binary"
	"image"
	"image/draw"
	"image/jpeg"
	"image/png"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"
)

const (
	shmFrameMagic      = "DCFR"
	shmFrameVersion    = uint32(1)
	shmFrameHeaderSize = 64
	dirtyTileSize      = 16
)

var secureFieldRoles = map[string]struct{}{
	"axsecuretextfield": {},
	"securetextfield":   {},
	"password":          {},
	"passwordfield":     {},
	"password field":    {},
}

var secureLabelRegex = regexp.MustCompile(
	`(?i)\b(password|passcode|passphrase|pin|otp|2fa|totp|cvv|cvc|security\s*code|` +
		`secret\s*key|api\s*key|private\s*key|recovery\s*phrase|seed\s*phrase|` +
		`mot\s+de\s+passe|contrase(?:n|ñ)a|passwort)\b`,
)

// DirtyRectInfo describes the bounding box of changed 16x16 tiles vs the previous frame.
type DirtyRectInfo struct {
	X            int  `json:"x"`
	Y            int  `json:"y"`
	Width        int  `json:"width"`
	Height       int  `json:"height"`
	ChangedTiles int  `json:"changed_tiles"`
	TotalTiles   int  `json:"total_tiles"`
	Changed      bool `json:"changed"`
}

// ShmFrameMeta points Python readers directly at the active double-buffered mmap slot.
type ShmFrameMeta struct {
	Path        string `json:"path"`
	Seq         uint64 `json:"seq"`
	Slot        int    `json:"slot"`
	Offset      int    `json:"offset"`
	ByteLength  int    `json:"byte_length"`
	Width       int    `json:"width"`
	Height      int    `json:"height"`
	Stride      int    `json:"stride"`
	PixelFormat string `json:"pixel_format"`
	TimestampNs int64  `json:"timestamp_ns"`
}

func defaultShmFramePath() string {
	if env := os.Getenv("DECISIONSAI_SIDECAR_SHM_PATH"); env != "" {
		return expandHome(env)
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return filepath.Join(os.TempDir(), "decisionsai-frames.shm")
	}
	return filepath.Join(home, ".decisions", "cache", "sidecar_frames.shm")
}

func isSecureElementMap(el map[string]any) bool {
	if el == nil {
		return false
	}
	role := strings.ToLower(strings.TrimSpace(stringOrDefault(el["role"], stringOrDefault(el["control_type"], ""))))
	if _, ok := secureFieldRoles[role]; ok || strings.Contains(role, "secure") || strings.Contains(role, "password") {
		return true
	}
	for _, key := range []string{"title", "label", "name", "placeholder", "id", "help"} {
		if val, ok := el[key].(string); ok && strings.TrimSpace(val) != "" {
			if secureLabelRegex.MatchString(val) {
				return true
			}
		}
	}
	return false
}

// collectSecureRects merges explicit params["secure_rects"], params["ax_elements"],
// and cached AX elements (scaled by scaleFactor when AX rects are in logical points).
func collectSecureRects(params map[string]any, scaleFactor float64) [][4]int {
	if scaleFactor <= 0 {
		scaleFactor = 1.0
	}
	var out [][4]int
	const pad = 6

	// 1. Explicit secure_rects (already in image pixel coordinates per LiveFrames/sidecar contract)
	if rawRects, ok := params["secure_rects"].([]any); ok {
		for _, item := range rawRects {
			if arr, ok := item.([]any); ok && len(arr) == 4 {
				x, y, w, h := toInt(arr[0]), toInt(arr[1]), toInt(arr[2]), toInt(arr[3])
				if w > 0 && h > 0 {
					out = append(out, [4]int{x, y, w, h})
				}
			}
		}
	}

	appendFromElements := func(elems []map[string]any, scale float64) {
		for _, el := range elems {
			if !isSecureElementMap(el) {
				continue
			}
			rectMap, ok := el["rect"].(map[string]any)
			if !ok {
				rectMap = el
			}
			lx, ly, lw, lh := toFloat(rectMap["x"]), toFloat(rectMap["y"]), toFloat(rectMap["w"]), toFloat(rectMap["h"])
			if lw <= 0 || lh <= 0 {
				continue
			}
			px := int(lx*scale) - pad
			py := int(ly*scale) - pad
			pw := int(lw*scale) + 2*pad
			ph := int(lh*scale) + 2*pad
			if px < 0 {
				px = 0
			}
			if py < 0 {
				py = 0
			}
			out = append(out, [4]int{px, py, pw, ph})
		}
	}

	// 2. params["ax_elements"]
	if rawAX, ok := params["ax_elements"].([]any); ok {
		converted := make([]map[string]any, 0, len(rawAX))
		for _, item := range rawAX {
			if m, ok := item.(map[string]any); ok {
				converted = append(converted, m)
			}
		}
		appendFromElements(converted, scaleFactor)
	}

	// 3. Fallback to hot elementCache if auto_mask_cached_ax is not explicitly false
	if autoMask, ok := params["auto_mask_cached_ax"].(bool); !ok || autoMask {
		elementCache.mu.Lock()
		cachedCopy := make([]map[string]any, len(elementCache.elements))
		copy(cachedCopy, elementCache.elements)
		elementCache.mu.Unlock()
		if len(cachedCopy) > 0 {
			appendFromElements(cachedCopy, scaleFactor)
		}
	}

	return out
}

func toRGBAImage(src image.Image) *image.RGBA {
	if rgba, ok := src.(*image.RGBA); ok && rgba.Rect.Min.X == 0 && rgba.Rect.Min.Y == 0 {
		return rgba
	}
	b := src.Bounds()
	dst := image.NewRGBA(image.Rect(0, 0, b.Dx(), b.Dy()))
	draw.Draw(dst, dst.Bounds(), src, b.Min, draw.Src)
	return dst
}

// maskSecureRectsRGBA fills every rectangle in rects solid opaque black (0, 0, 0, 255) in-place.
func maskSecureRectsRGBA(img *image.RGBA, rects [][4]int) int {
	if img == nil || len(rects) == 0 {
		return 0
	}
	w := img.Rect.Dx()
	h := img.Rect.Dy()
	applied := 0

	for _, r := range rects {
		x0 := r[0]
		y0 := r[1]
		x1 := r[0] + r[2]
		y1 := r[1] + r[3]
		if x0 < 0 {
			x0 = 0
		}
		if y0 < 0 {
			y0 = 0
		}
		if x1 > w {
			x1 = w
		}
		if y1 > h {
			y1 = h
		}
		if x1 <= x0 || y1 <= y0 {
			continue
		}
		applied++
		rowSpan := (x1 - x0) * 4
		firstRowOffset := y0*img.Stride + x0*4
		firstRow := img.Pix[firstRowOffset : firstRowOffset+rowSpan]
		for i := 0; i < rowSpan; i += 4 {
			firstRow[i] = 0
			firstRow[i+1] = 0
			firstRow[i+2] = 0
			firstRow[i+3] = 255
		}
		for y := y0 + 1; y < y1; y++ {
			off := y*img.Stride + x0*4
			copy(img.Pix[off:off+rowSpan], firstRow)
		}
	}
	return applied
}

// computeDirtyTileBounds compares 16x16 RGBA tiles between prevPix and currPix.
func computeDirtyTileBounds(prevPix, currPix []byte, width, height, stride int) DirtyRectInfo {
	tilesX := (width + dirtyTileSize - 1) / dirtyTileSize
	tilesY := (height + dirtyTileSize - 1) / dirtyTileSize
	totalTiles := tilesX * tilesY
	if totalTiles <= 0 {
		return DirtyRectInfo{}
	}
	if len(prevPix) != len(currPix) || len(currPix) < height*stride {
		return DirtyRectInfo{
			X: 0, Y: 0, Width: width, Height: height,
			ChangedTiles: totalTiles, TotalTiles: totalTiles, Changed: true,
		}
	}

	minTX, minTY := tilesX, tilesY
	maxTX, maxTY := -1, -1
	changed := 0

	for ty := 0; ty < tilesY; ty++ {
		yStart := ty * dirtyTileSize
		yEnd := yStart + dirtyTileSize
		if yEnd > height {
			yEnd = height
		}
		for tx := 0; tx < tilesX; tx++ {
			xStart := tx * dirtyTileSize
			xEnd := xStart + dirtyTileSize
			if xEnd > width {
				xEnd = width
			}
			spanBytes := (xEnd - xStart) * 4
			tileDiff := false
			for y := yStart; y < yEnd; y++ {
				off := y*stride + xStart*4
				if !bytes.Equal(prevPix[off:off+spanBytes], currPix[off:off+spanBytes]) {
					tileDiff = true
					break
				}
			}
			if tileDiff {
				changed++
				if tx < minTX {
					minTX = tx
				}
				if ty < minTY {
					minTY = ty
				}
				if tx > maxTX {
					maxTX = tx
				}
				if ty > maxTY {
					maxTY = ty
				}
			}
		}
	}

	if changed == 0 {
		return DirtyRectInfo{
			ChangedTiles: 0,
			TotalTiles:   totalTiles,
			Changed:      false,
		}
	}

	dx := minTX * dirtyTileSize
	dy := minTY * dirtyTileSize
	dw := (maxTX+1)*dirtyTileSize - dx
	dh := (maxTY+1)*dirtyTileSize - dy
	if dx+dw > width {
		dw = width - dx
	}
	if dy+dh > height {
		dh = height - dy
	}
	return DirtyRectInfo{
		X:            dx,
		Y:            dy,
		Width:        dw,
		Height:       dh,
		ChangedTiles: changed,
		TotalTiles:   totalTiles,
		Changed:      true,
	}
}

func cropRGBA(img *image.RGBA, x, y, w, h int) *image.RGBA {
	if x < 0 {
		x = 0
	}
	if y < 0 {
		y = 0
	}
	maxW := img.Rect.Dx()
	maxH := img.Rect.Dy()
	if x+w > maxW {
		w = maxW - x
	}
	if y+h > maxH {
		h = maxH - y
	}
	if w <= 0 || h <= 0 {
		return img
	}
	if x == 0 && y == 0 && w == maxW && h == maxH {
		return img
	}
	dst := image.NewRGBA(image.Rect(0, 0, w, h))
	rowBytes := w * 4
	for row := 0; row < h; row++ {
		srcOff := (y+row)*img.Stride + x*4
		dstOff := row * dst.Stride
		copy(dst.Pix[dstOff:dstOff+rowBytes], img.Pix[srcOff:srcOff+rowBytes])
	}
	return dst
}

func encodeRGBA(img *image.RGBA, format string, jpegQuality int) ([]byte, string, error) {
	var buf bytes.Buffer
	fmtLower := strings.ToLower(strings.TrimSpace(format))
	if fmtLower == "jpeg" || fmtLower == "jpg" {
		if jpegQuality <= 0 || jpegQuality > 100 {
			jpegQuality = 82
		}
		if err := jpeg.Encode(&buf, img, &jpeg.Options{Quality: jpegQuality}); err != nil {
			return nil, "", err
		}
		return buf.Bytes(), "image/jpeg", nil
	}
	enc := png.Encoder{CompressionLevel: png.BestSpeed}
	if err := enc.Encode(&buf, img); err != nil {
		return nil, "", err
	}
	return buf.Bytes(), "image/png", nil
}

func writeShmHeader(hdr []byte, seq uint64, slot uint32, w, h, stride, slotCap int, dirty DirtyRectInfo, tsNs int64) {
	copy(hdr[0:4], []byte(shmFrameMagic))
	binary.LittleEndian.PutUint32(hdr[4:8], shmFrameVersion)
	binary.LittleEndian.PutUint64(hdr[8:16], seq)
	binary.LittleEndian.PutUint32(hdr[16:20], slot)
	binary.LittleEndian.PutUint32(hdr[20:24], uint32(w))
	binary.LittleEndian.PutUint32(hdr[24:28], uint32(h))
	binary.LittleEndian.PutUint32(hdr[28:32], uint32(stride))
	binary.LittleEndian.PutUint32(hdr[32:36], uint32(slotCap))
	binary.LittleEndian.PutUint32(hdr[36:40], uint32(dirty.X))
	binary.LittleEndian.PutUint32(hdr[40:44], uint32(dirty.Y))
	binary.LittleEndian.PutUint32(hdr[44:48], uint32(dirty.Width))
	binary.LittleEndian.PutUint32(hdr[48:52], uint32(dirty.Height))
	binary.LittleEndian.PutUint32(hdr[52:56], uint32(dirty.ChangedTiles))
	binary.LittleEndian.PutUint32(hdr[56:60], uint32(dirty.TotalTiles))
	// Store low 32 bits of unix millis in 60:64 so full header stays compact at 64 bytes
	binary.LittleEndian.PutUint32(hdr[60:64], uint32(uint64(tsNs/int64(time.Millisecond))&0xffffffff))
}

var globalFrameRing = newPlatformFrameRing()
var prevFrameState struct {
	mu     sync.Mutex
	pix    []byte
	width  int
	height int
}

// processCapturedFrame decodes raw PNG bytes once, applies native Go secure-field
// black-box masking, computes 16x16 dirty-rect delta, publishes to the POSIX mmap
// double-buffered ring, and optionally crops/encodes or returns zero-copy shm metadata.
func processCapturedFrame(rawPNG []byte, params map[string]any, scaleFactor float64) (map[string]any, error) {
	decoded, err := png.Decode(bytes.NewReader(rawPNG))
	if err != nil {
		return nil, err
	}
	rgba := toRGBAImage(decoded)
	w := rgba.Rect.Dx()
	h := rgba.Rect.Dy()

	// 1. Native Go secure-field pixel redaction BEFORE mmap write or image encoding
	rects := collectSecureRects(params, scaleFactor)
	maskedCount := maskSecureRectsRGBA(rgba, rects)

	// 2. Compute 16x16 dirty-tile bounding box vs previous captured frame
	prevFrameState.mu.Lock()
	dirty := computeDirtyTileBounds(prevFrameState.pix, rgba.Pix, w, h, rgba.Stride)
	if cap(prevFrameState.pix) < len(rgba.Pix) {
		prevFrameState.pix = make([]byte, len(rgba.Pix))
	} else {
		prevFrameState.pix = prevFrameState.pix[:len(rgba.Pix)]
	}
	copy(prevFrameState.pix, rgba.Pix)
	prevFrameState.width = w
	prevFrameState.height = h
	prevFrameState.mu.Unlock()

	// 3. Publish masked RGBA pixels to double-buffered mmap frame ring
	tsNs := time.Now().UnixNano()
	shmMeta, shmErr := globalFrameRing.Publish(rgba, dirty, tsNs)

	out := map[string]any{
		"type":                 "screenshot",
		"secure_masked_native": true,
		"secure_fields_masked": maskedCount,
		"physical_width":       w,
		"physical_height":      h,
		"dirty_rect": map[string]any{
			"x":             dirty.X,
			"y":             dirty.Y,
			"width":         dirty.Width,
			"height":        dirty.Height,
			"changed_tiles": dirty.ChangedTiles,
			"total_tiles":   dirty.TotalTiles,
			"changed":       dirty.Changed,
		},
	}
	if shmErr == nil && shmMeta != nil {
		out["shm_frame"] = shmMeta
	}

	// 4. Zero-copy shared-memory transport: skip PNG/JPEG re-encoding and Base64 completely!
	transport, _ := params["transport"].(string)
	if strings.EqualFold(transport, "shm") && shmErr == nil && shmMeta != nil {
		out["transport"] = "shm"
		out["mime_type"] = "application/x-rgba-shm"
		return out, nil
	}

	// 5. Optional ROI crop (explicit roi param or crop_to_dirty=true)
	targetImg := rgba
	if roiMap, ok := params["roi"].(map[string]any); ok {
		rx, ry, rw, rh := toInt(roiMap["x"]), toInt(roiMap["y"]), toInt(roiMap["w"]), toInt(roiMap["h"])
		if rw == 0 {
			rw = toInt(roiMap["width"])
		}
		if rh == 0 {
			rh = toInt(roiMap["height"])
		}
		if rw > 0 && rh > 0 {
			targetImg = cropRGBA(rgba, rx, ry, rw, rh)
			out["cropped_roi"] = map[string]any{"x": rx, "y": ry, "width": targetImg.Rect.Dx(), "height": targetImg.Rect.Dy()}
		}
	} else if cropDirty, _ := params["crop_to_dirty"].(bool); cropDirty && dirty.Changed && dirty.Width > 0 && dirty.Height > 0 {
		targetImg = cropRGBA(rgba, dirty.X, dirty.Y, dirty.Width, dirty.Height)
		out["cropped_roi"] = map[string]any{"x": dirty.X, "y": dirty.Y, "width": targetImg.Rect.Dx(), "height": targetImg.Rect.Dy()}
	}

	format, _ := params["format"].(string)
	quality := toInt(params["quality"])
	if format == "" && maskedCount == 0 && targetImg == rgba {
		// Fast path: when caller requested standard full PNG and 0 secure rects needed masking,
		// reuse rawPNG directly without re-compressing PNG bytes!
		out["mime_type"] = "image/png"
		out["data"] = encodeBase64(rawPNG)
		return out, nil
	}

	encodedBytes, mimeType, encErr := encodeRGBA(targetImg, format, quality)
	if encErr != nil {
		return nil, encErr
	}
	out["mime_type"] = mimeType
	out["data"] = encodeBase64(encodedBytes)
	return out, nil
}

func encodeBase64(b []byte) string {
	const std = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
	// Standard encoding via stdlib base64
	var buf bytes.Buffer
	_ = std
	return stdBase64Encode(b, &buf)
}
