//go:build windows

package main

import (
	"bytes"
	"encoding/base64"
	"fmt"
	"image"
)

func stdBase64Encode(b []byte, _ *bytes.Buffer) string {
	return base64.StdEncoding.EncodeToString(b)
}

type windowsStubFrameRing struct{}

func newPlatformFrameRing() *windowsStubFrameRing {
	return &windowsStubFrameRing{}
}

func (r *windowsStubFrameRing) Publish(_ *image.RGBA, _ DirtyRectInfo, _ int64) (*ShmFrameMeta, error) {
	return nil, fmt.Errorf("posix mmap ring unavailable on windows")
}

func (r *windowsStubFrameRing) Path() string {
	return ""
}

func (r *windowsStubFrameRing) Close() {}
