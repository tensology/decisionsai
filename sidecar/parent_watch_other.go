//go:build !darwin

package main

// watchParentProcess is a no-op on platforms without kqueue EVFILT_PROC.
func watchParentProcess(parentPID int) <-chan struct{} {
	return make(chan struct{})
}
