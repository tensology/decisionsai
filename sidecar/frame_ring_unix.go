//go:build !windows

package main

import (
	"encoding/base64"
	"bytes"
	"fmt"
	"image"
	"os"
	"path/filepath"
	"sync"
	"syscall"
)

func stdBase64Encode(b []byte, _ *bytes.Buffer) string {
	return base64.StdEncoding.EncodeToString(b)
}

type unixMmapFrameRing struct {
	mu       sync.Mutex
	path     string
	file     *os.File
	mapped   []byte
	slotCap  int
	seq      uint64
	nextSlot uint32
}

func newPlatformFrameRing() *unixMmapFrameRing {
	return &unixMmapFrameRing{
		path: defaultShmFramePath(),
	}
}

func (r *unixMmapFrameRing) ensureCapacityLocked(neededSlotBytes int) error {
	if r.mapped != nil && r.slotCap >= neededSlotBytes {
		return nil
	}
	if r.mapped != nil {
		_ = syscall.Munmap(r.mapped)
		r.mapped = nil
	}
	if r.file == nil {
		if err := os.MkdirAll(filepath.Dir(r.path), 0o700); err != nil {
			return err
		}
		f, err := os.OpenFile(r.path, os.O_RDWR|os.O_CREATE, 0o600)
		if err != nil {
			return err
		}
		_ = os.Chmod(r.path, 0o600)
		r.file = f
	}
	// Round slot capacity up to 4 KiB page boundary
	slotCap := (neededSlotBytes + 4095) &^ 4095
	totalSize := shmFrameHeaderSize + 2*slotCap
	if err := r.file.Truncate(int64(totalSize)); err != nil {
		return fmt.Errorf("truncate shm ring: %w", err)
	}
	mem, err := syscall.Mmap(
		int(r.file.Fd()),
		0,
		totalSize,
		syscall.PROT_READ|syscall.PROT_WRITE,
		syscall.MAP_SHARED,
	)
	if err != nil {
		return fmt.Errorf("mmap shm ring: %w", err)
	}
	r.mapped = mem
	r.slotCap = slotCap
	return nil
}

func (r *unixMmapFrameRing) Publish(img *image.RGBA, dirty DirtyRectInfo, tsNs int64) (*ShmFrameMeta, error) {
	if img == nil {
		return nil, fmt.Errorf("nil RGBA image")
	}
	needed := len(img.Pix)
	r.mu.Lock()
	defer r.mu.Unlock()

	if err := r.ensureCapacityLocked(needed); err != nil {
		return nil, err
	}

	slot := r.nextSlot
	r.nextSlot = 1 - slot
	r.seq++

	offset := shmFrameHeaderSize + int(slot)*r.slotCap
	copy(r.mapped[offset:offset+needed], img.Pix)
	writeShmHeader(
		r.mapped[:shmFrameHeaderSize],
		r.seq,
		slot,
		img.Rect.Dx(),
		img.Rect.Dy(),
		img.Stride,
		r.slotCap,
		dirty,
		tsNs,
	)

	return &ShmFrameMeta{
		Path:        r.path,
		Seq:         r.seq,
		Slot:        int(slot),
		Offset:      offset,
		ByteLength:  needed,
		Width:       img.Rect.Dx(),
		Height:      img.Rect.Dy(),
		Stride:      img.Stride,
		PixelFormat: "RGBA",
		TimestampNs: tsNs,
	}, nil
}

func (r *unixMmapFrameRing) Path() string {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.path
}

func (r *unixMmapFrameRing) Close() {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.mapped != nil {
		_ = syscall.Munmap(r.mapped)
		r.mapped = nil
	}
	if r.file != nil {
		_ = r.file.Close()
		r.file = nil
	}
}
