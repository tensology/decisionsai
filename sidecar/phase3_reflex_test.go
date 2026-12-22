//go:build !windows

package main

import (
	"bytes"
	"encoding/base64"
	"encoding/binary"
	"fmt"
	"image"
	"image/color"
	"image/png"
	"net"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func encodeTestPNG(t *testing.T, img *image.RGBA) []byte {
	t.Helper()
	var buf bytes.Buffer
	if err := png.Encode(&buf, img); err != nil {
		t.Fatalf("encode test png: %v", err)
	}
	return buf.Bytes()
}

func makeSolidRGBA(w, h int, c color.RGBA) *image.RGBA {
	img := image.NewRGBA(image.Rect(0, 0, w, h))
	for y := 0; y < h; y++ {
		for x := 0; x < w; x++ {
			img.SetRGBA(x, y, c)
		}
	}
	return img
}

func TestUDSMultiplexedRPC(t *testing.T) {
	sockPath := filepath.Join("/tmp", fmt.Sprintf("dai-uds-%d.sock", time.Now().UnixNano()))
	t.Cleanup(func() {
		stopUDSServer()
		_ = os.Remove(sockPath)
	})

	handlers := map[string]ToolHandler{
		"echo": func(params map[string]any) (any, error) {
			return map[string]any{"msg": params["msg"]}, nil
		},
		"click_at": func(params map[string]any) (any, error) {
			return map[string]any{"clicked": true}, nil
		},
		"get_ui_state": handleGetUIState,
	}

	boundPath, err := startUDSServer(handlers, sockPath)
	if err != nil {
		t.Fatalf("startUDSServer failed: %v", err)
	}
	if boundPath != sockPath {
		t.Fatalf("expected boundPath=%s, got %s", sockPath, boundPath)
	}

	conn, err := net.DialTimeout("unix", sockPath, time.Second)
	if err != nil {
		t.Fatalf("dial unix socket: %v", err)
	}
	defer conn.Close()

	// 1. Health check over persistent UDS
	if err := writeFramedJSON(conn, udsRPCRequest{Op: "health", ID: "h-1"}); err != nil {
		t.Fatalf("write health req: %v", err)
	}
	var healthResp udsRPCResponse
	if err := readFramedJSON(conn, &healthResp); err != nil {
		t.Fatalf("read health resp: %v", err)
	}
	if !healthResp.OK || healthResp.ID != "h-1" {
		t.Fatalf("unexpected health response: %+v", healthResp)
	}
	healthMap, ok := healthResp.Result.(map[string]any)
	if !ok {
		t.Fatalf("expected health map, got %T", healthResp.Result)
	}
	if healthMap["unix_socket"] != sockPath {
		t.Fatalf("expected unix_socket=%s, got %v", sockPath, healthMap["unix_socket"])
	}

	// 2. Concurrent multiplexed calls over the SAME open Unix socket
	const N = 8
	var writeMu sync.Mutex
	results := make(map[string]string, N)
	var resMu sync.Mutex

	var wg sync.WaitGroup
	for i := 0; i < N; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			id := fmt.Sprintf("req-%d", idx)
			msg := fmt.Sprintf("payload-%d", idx)
			writeMu.Lock()
			wErr := writeFramedJSON(conn, udsRPCRequest{
				Op:     "tool",
				ID:     id,
				Tool:   "echo",
				Params: map[string]any{"msg": msg},
			})
			writeMu.Unlock()
			if wErr != nil {
				t.Errorf("write %s: %v", id, wErr)
			}
		}(i)
	}
	wg.Wait()

	for i := 0; i < N; i++ {
		var resp udsRPCResponse
		if err := readFramedJSON(conn, &resp); err != nil {
			t.Fatalf("read multiplexed resp %d: %v", i, err)
		}
		if !resp.OK {
			t.Fatalf("resp not ok: %+v", resp)
		}
		rm, _ := resp.Result.(map[string]any)
		got, _ := rm["msg"].(string)
		resMu.Lock()
		results[resp.ID] = got
		resMu.Unlock()
	}

	for i := 0; i < N; i++ {
		id := fmt.Sprintf("req-%d", i)
		want := fmt.Sprintf("payload-%d", i)
		if results[id] != want {
			t.Fatalf("multiplex mismatch for %s: got %q, want %q", id, results[id], want)
		}
	}
}

func TestNativeSecureFieldMaskingShmRingAndDirtyTiles(t *testing.T) {
	shmPath := filepath.Join("/tmp", fmt.Sprintf("dai-shm-%d.shm", time.Now().UnixNano()))
	origRing := globalFrameRing
	testRing := &unixMmapFrameRing{path: shmPath}
	globalFrameRing = testRing
	prevFrameState.mu.Lock()
	prevFrameState.pix = nil
	prevFrameState.mu.Unlock()
	elementCache.mu.Lock()
	origElems := elementCache.elements
	elementCache.elements = nil
	elementCache.mu.Unlock()

	t.Cleanup(func() {
		testRing.Close()
		_ = os.Remove(shmPath)
		globalFrameRing = origRing
		elementCache.mu.Lock()
		elementCache.elements = origElems
		elementCache.mu.Unlock()
	})

	bg := color.RGBA{R: 240, G: 230, B: 220, A: 255}
	img := makeSolidRGBA(128, 96, bg)
	rawPNG := encodeTestPNG(t, img)

	// Pass one explicit pixel secure_rect [10, 12, 20, 14] and one logical AXSecureTextField
	// at logical (30, 20, 15, 10) with scaleFactor=2.0 -> pixel (60-6, 40-6, 30+12, 20+12) = (54, 34, 42, 32).
	params := map[string]any{
		"secure_rects": []any{
			[]any{10, 12, 20, 14},
		},
		"ax_elements": []any{
			map[string]any{
				"role": "AXSecureTextField",
				"rect": map[string]any{"x": 30, "y": 20, "w": 15, "h": 10},
			},
			map[string]any{
				"role":  "AXTextField",
				"title": "Search query",
				"rect":  map[string]any{"x": 2, "y": 2, "w": 8, "h": 8},
			},
		},
	}

	res, err := processCapturedFrame(rawPNG, params, 2.0)
	if err != nil {
		t.Fatalf("processCapturedFrame failed: %v", err)
	}
	if res["secure_masked_native"] != true {
		t.Fatalf("expected secure_masked_native=true")
	}
	if res["secure_fields_masked"] != 2 {
		t.Fatalf("expected 2 secure fields masked, got %v", res["secure_fields_masked"])
	}

	// Verify encoded PNG has solid black pixels in both masked regions and untouched bg outside
	b64, _ := res["data"].(string)
	pngBytes, err := base64.StdEncoding.DecodeString(b64)
	if err != nil {
		t.Fatalf("decode base64 png: %v", err)
	}
	outImg, err := png.Decode(bytes.NewReader(pngBytes))
	if err != nil {
		t.Fatalf("decode output png: %v", err)
	}
	outRGBA := toRGBAImage(outImg)
	black := color.RGBA{R: 0, G: 0, B: 0, A: 255}
	if got := outRGBA.RGBAAt(15, 18); got != black {
		t.Fatalf("explicit secure_rect pixel not masked: got %+v", got)
	}
	if got := outRGBA.RGBAAt(70, 48); got != black {
		t.Fatalf("AXSecureTextField scaled pixel not masked: got %+v", got)
	}
	if got := outRGBA.RGBAAt(5, 5); got != bg {
		t.Fatalf("non-secure search field should remain unmasked: got %+v, want %+v", got, bg)
	}

	// Verify POSIX mmap file header & zero-copy RGBA slot bytes match the masked image
	shmMeta, ok := res["shm_frame"].(*ShmFrameMeta)
	if !ok || shmMeta == nil {
		t.Fatalf("expected shm_frame metadata, got %T", res["shm_frame"])
	}
	rawShm, err := os.ReadFile(shmPath)
	if err != nil {
		t.Fatalf("read shm file: %v", err)
	}
	if string(rawShm[:4]) != shmFrameMagic {
		t.Fatalf("bad shm magic: %q", string(rawShm[:4]))
	}
	seq := binary.LittleEndian.Uint64(rawShm[8:16])
	if seq != 1 || shmMeta.Slot != 0 {
		t.Fatalf("expected seq=1 slot=0, got seq=%d slot=%d", seq, shmMeta.Slot)
	}
	slotBytes := rawShm[shmMeta.Offset : shmMeta.Offset+shmMeta.ByteLength]
	if !bytes.Equal(slotBytes, outRGBA.Pix) {
		t.Fatalf("mmap RGBA slot bytes do not match masked RGBA pixels")
	}

	// Frame 2: identical pixels -> 0 dirty tiles, slot flips to 1, transport="shm" omits base64
	shmOnlyParams := map[string]any{
		"transport":    "shm",
		"secure_rects": params["secure_rects"],
		"ax_elements":  params["ax_elements"],
	}
	res2, err := processCapturedFrame(rawPNG, shmOnlyParams, 2.0)
	if err != nil {
		t.Fatalf("frame 2 failed: %v", err)
	}
	if _, hasData := res2["data"]; hasData {
		t.Fatalf("transport=shm must omit base64 data field")
	}
	dirty2, _ := res2["dirty_rect"].(map[string]any)
	if dirty2["changed"] != false || dirty2["changed_tiles"] != 0 {
		t.Fatalf("expected 0 dirty tiles on identical frame, got %+v", dirty2)
	}
	shmMeta2 := res2["shm_frame"].(*ShmFrameMeta)
	if shmMeta2.Slot != 1 || shmMeta2.Seq != 2 {
		t.Fatalf("expected double-buffer flip to slot=1 seq=2, got slot=%d seq=%d", shmMeta2.Slot, shmMeta2.Seq)
	}

	// Frame 3: mutate 1 pixel at (105, 70) -> tile (6, 4) -> dirty rect (96, 64, 16, 16) & crop_to_dirty=true
	img3 := makeSolidRGBA(128, 96, bg)
	img3.SetRGBA(105, 70, color.RGBA{R: 12, G: 200, B: 45, A: 255})
	rawPNG3 := encodeTestPNG(t, img3)
	res3, err := processCapturedFrame(rawPNG3, map[string]any{
		"crop_to_dirty": true,
		"secure_rects":  params["secure_rects"],
		"ax_elements":   params["ax_elements"],
	}, 2.0)
	if err != nil {
		t.Fatalf("frame 3 failed: %v", err)
	}
	dirty3, _ := res3["dirty_rect"].(map[string]any)
	if dirty3["changed"] != true || dirty3["changed_tiles"] != 1 ||
		dirty3["x"] != 96 || dirty3["y"] != 64 || dirty3["width"] != 16 || dirty3["height"] != 16 {
		t.Fatalf("unexpected dirty3 rect: %+v", dirty3)
	}
	cropBytes, _ := base64.StdEncoding.DecodeString(res3["data"].(string))
	cropImg, err := png.Decode(bytes.NewReader(cropBytes))
	if err != nil {
		t.Fatalf("decode cropped png: %v", err)
	}
	if cropImg.Bounds().Dx() != 16 || cropImg.Bounds().Dy() != 16 {
		t.Fatalf("expected 16x16 cropped dirty ROI, got %dx%d", cropImg.Bounds().Dx(), cropImg.Bounds().Dy())
	}
}

func TestUIWatcherAwaitAndCachedAXTree(t *testing.T) {
	var treeCalls atomic.Int32
	handlers := map[string]ToolHandler{
		"get_window_tree": func(params map[string]any) (any, error) {
			n := treeCalls.Add(1)
			elems := []map[string]any{
				{"id": 0, "role": "AXButton", "name": "Run", "rect": map[string]any{"x": 10, "y": 20, "w": 80, "h": 28}},
			}
			elementCache.mu.Lock()
			elementCache.pid = 4242
			elementCache.tableID = fmt.Sprintf("tbl_4242_%d", n)
			elementCache.elements = elems
			elementCache.mu.Unlock()
			markAXTreeCached()
			return map[string]any{
				"pid":           4242,
				"table_id":      fmt.Sprintf("tbl_4242_%d", n),
				"element_count": 1,
				"elements":      elems,
			}, nil
		},
	}

	// Force initial refresh
	r1, err := handleGetCachedAXTree(handlers, map[string]any{"force_refresh": true})
	if err != nil {
		t.Fatalf("get_cached_ax_tree 1: %v", err)
	}
	m1 := r1.(map[string]any)
	if m1["cache_hit"] != false || treeCalls.Load() != 1 {
		t.Fatalf("expected miss on initial call, got hit=%v calls=%d", m1["cache_hit"], treeCalls.Load())
	}

	// Immediate second read hits cache without calling get_window_tree
	r2, err := handleGetCachedAXTree(handlers, map[string]any{"pid": 4242})
	if err != nil {
		t.Fatalf("get_cached_ax_tree 2: %v", err)
	}
	m2 := r2.(map[string]any)
	if m2["cache_hit"] != true || treeCalls.Load() != 1 {
		t.Fatalf("expected cache_hit=true with treeCalls=1, got hit=%v calls=%d", m2["cache_hit"], treeCalls.Load())
	}

	// Await UI change wakes promptly when a mutating tool executes
	waitDone := make(chan map[string]any, 1)
	go func() {
		res, _ := handleAwaitUICondition(map[string]any{
			"kind":       "ui_change",
			"timeout_ms": 1500,
		})
		waitDone <- res.(map[string]any)
	}()

	time.Sleep(15 * time.Millisecond)
	notifyUIWatcherAfterTool("click_at")

	select {
	case wRes := <-waitDone:
		if wRes["satisfied"] != true {
			t.Fatalf("expected await_ui_condition satisfied=true, got %+v", wRes)
		}
		if elapsed, _ := wRes["elapsed_ms"].(float64); elapsed > 400 {
			t.Fatalf("expected fast cond wakeup (<400ms), got %.2fms", elapsed)
		}
	case <-time.After(time.Second):
		t.Fatalf("await_ui_condition timed out waiting for Broadcast")
	}

	// Subsequent get_cached_ax_tree detects uiGen bump and refreshes automatically
	r3, err := handleGetCachedAXTree(handlers, map[string]any{"pid": 4242})
	if err != nil {
		t.Fatalf("get_cached_ax_tree 3: %v", err)
	}
	m3 := r3.(map[string]any)
	if m3["cache_hit"] != false || treeCalls.Load() != 2 {
		t.Fatalf("expected cache invalidation after mutating tool, got hit=%v calls=%d", m3["cache_hit"], treeCalls.Load())
	}
}
