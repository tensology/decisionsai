// uds_rpc.go — Persistent Unix Domain Socket length-prefixed JSON RPC server (Phase 3 / WS-5)
package main

import (
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"os"
	"path/filepath"
	"runtime"
	"sync"
	"time"
)

const maxUDSFrameBytes = 32 * 1024 * 1024

type udsRPCRequest struct {
	Op     string         `json:"op"` // "health" or "tool"
	ID     string         `json:"id,omitempty"`
	Tool   string         `json:"tool,omitempty"`
	Params map[string]any `json:"params,omitempty"`
}

type udsRPCResponse struct {
	ID     string `json:"id,omitempty"`
	OK     bool   `json:"ok"`
	Result any    `json:"result,omitempty"`
	Error  string `json:"error,omitempty"`
}

var (
	activeUDSSocketPath string
	activeUDSListener   net.Listener
	activeUDSMu         sync.Mutex
)

func defaultSidecarSocketPath() string {
	if env := os.Getenv("DECISIONSAI_SIDECAR_SOCKET"); env != "" {
		return expandHome(env)
	}
	if runtime.GOOS == "windows" {
		return ""
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return filepath.Join(os.TempDir(), "decisionsai-sidecar.sock")
	}
	return filepath.Join(home, ".decisions", "cache", "sidecar.sock")
}

func currentUDSSocketPath() string {
	activeUDSMu.Lock()
	defer activeUDSMu.Unlock()
	return activeUDSSocketPath
}

func startUDSServer(handlers map[string]ToolHandler, customPath string) (string, error) {
	if runtime.GOOS == "windows" {
		return "", nil
	}
	sockPath := customPath
	if sockPath == "" {
		sockPath = defaultSidecarSocketPath()
	}
	if sockPath == "" {
		return "", nil
	}

	if err := os.MkdirAll(filepath.Dir(sockPath), 0o700); err != nil {
		return "", fmt.Errorf("mkdir socket dir: %w", err)
	}

	// If an existing socket file is present, check whether a live sidecar owns it.
	if _, err := os.Stat(sockPath); err == nil {
		conn, dialErr := net.DialTimeout("unix", sockPath, 150*time.Millisecond)
		if dialErr == nil {
			_ = conn.Close()
			return "", fmt.Errorf("unix socket %s already in use by active sidecar", sockPath)
		}
		_ = os.Remove(sockPath)
	}

	ln, err := net.Listen("unix", sockPath)
	if err != nil {
		return "", fmt.Errorf("listen unix %s: %w", sockPath, err)
	}
	_ = os.Chmod(sockPath, 0o600)

	activeUDSMu.Lock()
	activeUDSSocketPath = sockPath
	activeUDSListener = ln
	activeUDSMu.Unlock()

	log.Printf("[sidecar] Persistent Unix socket RPC on %s", sockPath)

	go func() {
		for {
			conn, acceptErr := ln.Accept()
			if acceptErr != nil {
				if errors.Is(acceptErr, net.ErrClosed) {
					return
				}
				continue
			}
			go serveUDSConn(conn, handlers)
		}
	}()

	return sockPath, nil
}

func stopUDSServer() {
	activeUDSMu.Lock()
	ln := activeUDSListener
	path := activeUDSSocketPath
	activeUDSListener = nil
	activeUDSSocketPath = ""
	activeUDSMu.Unlock()

	if ln != nil {
		_ = ln.Close()
	}
	if path != "" {
		_ = os.Remove(path)
	}
}

func readFramedJSON(r io.Reader, dst any) error {
	var hdr [4]byte
	if _, err := io.ReadFull(r, hdr[:]); err != nil {
		return err
	}
	n := binary.BigEndian.Uint32(hdr[:])
	if n == 0 || n > maxUDSFrameBytes {
		return fmt.Errorf("invalid UDS frame size: %d", n)
	}
	buf := make([]byte, n)
	if _, err := io.ReadFull(r, buf); err != nil {
		return err
	}
	return json.Unmarshal(buf, dst)
}

func writeFramedJSON(w io.Writer, v any) error {
	raw, err := json.Marshal(v)
	if err != nil {
		return err
	}
	if len(raw) > maxUDSFrameBytes {
		return fmt.Errorf("UDS response exceeds max frame size (%d bytes)", len(raw))
	}
	frame := make([]byte, 4+len(raw))
	binary.BigEndian.PutUint32(frame[:4], uint32(len(raw)))
	copy(frame[4:], raw)
	_, err = w.Write(frame)
	return err
}

func serveUDSConn(conn net.Conn, handlers map[string]ToolHandler) {
	defer conn.Close()
	var writeMu sync.Mutex

	send := func(resp udsRPCResponse) error {
		writeMu.Lock()
		defer writeMu.Unlock()
		return writeFramedJSON(conn, resp)
	}

	for {
		var req udsRPCRequest
		if err := readFramedJSON(conn, &req); err != nil {
			return
		}

		// Handle each request concurrently on the multiplexed connection.
		go func(r udsRPCRequest) {
			switch r.Op {
			case "health", "ping":
				_ = send(udsRPCResponse{
					ID:     r.ID,
					OK:     true,
					Result: buildHealthPayload(handlers),
				})
			case "tool", "":
				h, ok := handlers[r.Tool]
				if !ok {
					_ = send(udsRPCResponse{
						ID:    r.ID,
						OK:    false,
						Error: fmt.Sprintf("unknown tool: %s", r.Tool),
					})
					return
				}
				params := r.Params
				if params == nil {
					params = map[string]any{}
				}
				res, err := h(params)
				if err != nil {
					_ = send(udsRPCResponse{
						ID:    r.ID,
						OK:    false,
						Error: err.Error(),
					})
					return
				}
				notifyUIWatcherAfterTool(r.Tool)
				_ = send(udsRPCResponse{
					ID:     r.ID,
					OK:     true,
					Result: res,
				})
			default:
				_ = send(udsRPCResponse{
					ID:    r.ID,
					OK:    false,
					Error: fmt.Sprintf("unknown op: %s", r.Op),
				})
			}
		}(req)
	}
}
