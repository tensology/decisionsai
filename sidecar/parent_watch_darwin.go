//go:build darwin

package main

import (
	"log"
	"syscall"
)

// watchParentProcess returns a channel that closes as soon as parentPID exits
// (including on SIGKILL / Force Quit) using macOS kqueue EVFILT_PROC NOTE_EXIT.
// If parentPID <= 0, the returned channel never closes.
func watchParentProcess(parentPID int) <-chan struct{} {
	done := make(chan struct{})
	if parentPID <= 0 {
		return done
	}

	go func() {
		defer close(done)

		kq, err := syscall.Kqueue()
		if err != nil {
			log.Printf("[sidecar] kqueue failed for parent PID %d: %v", parentPID, err)
			return
		}
		defer syscall.Close(kq)

		ev := syscall.Kevent_t{
			Ident:  uint64(parentPID),
			Filter: syscall.EVFILT_PROC,
			Flags:  syscall.EV_ADD | syscall.EV_ENABLE | syscall.EV_ONESHOT,
			Fflags: syscall.NOTE_EXIT,
		}
		out := make([]syscall.Kevent_t, 1)
		for {
			n, err := syscall.Kevent(kq, []syscall.Kevent_t{ev}, out, nil)
			if err == syscall.EINTR {
				continue
			}
			if err != nil {
				// ESRCH means parentPID already exited before kevent registration.
				if err != syscall.ESRCH {
					log.Printf("[sidecar] kevent wait for parent PID %d ended: %v", parentPID, err)
				}
				return
			}
			if n > 0 {
				return
			}
		}
	}()

	return done
}
