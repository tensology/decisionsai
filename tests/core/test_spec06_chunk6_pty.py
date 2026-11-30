"""PTY setup runs after posix_spawn, never in a threaded parent's fork child."""

import asyncio
import errno
import json
import os
import select
import subprocess
import sys
import time

import pytest

from distr.core import terminal


def test_pty_spawn_uses_posix_spawn_and_preserves_terminal(tmp_path, monkeypatch):
    spawned = []
    original = subprocess.Popen._posix_spawn

    def record_spawn(self, *args, **kwargs):
        spawned.append(True)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "_posix_spawn", record_spawn)
    probe = (
        "import json,os,sys; "
        "print(json.dumps([os.getcwd(),os.environ['PTY_PROBE'],"
        "[os.isatty(i) for i in (0,1,2)],os.getsid(0)==os.getpid(),"
        "os.tcgetpgrp(0)==os.getpgrp(),"
        "os.path.exists('/dev/fd/'+os.environ['PTY_EXTRA_FD'])])); "
        "print('stderr-probe',file=sys.stderr); "
        "print('input='+input(),flush=True)"
    )
    extra_fd = os.open(tmp_path / "inherited", os.O_CREAT | os.O_RDWR, 0o600)
    os.set_inheritable(extra_fd, True)
    env = {**os.environ, "PTY_PROBE": "from-parent", "PTY_EXTRA_FD": str(extra_fd)}
    try:
        fd, pid, process = asyncio.run(terminal._spawn_pty_process(
            [sys.executable, "-I", "-S", "-c", probe], str(tmp_path), env
        ))
    finally:
        os.close(extra_fd)
    output = bytearray()
    try:
        os.write(fd, b"pty-input\n")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if not select.select([fd], [], [], 0.1)[0]:
                if process.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(fd, 65536)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    break
                raise
            if not chunk:
                break
            output.extend(chunk)
        assert process.wait(timeout=1) == 0
    finally:
        os.close(fd)
    assert spawned == [True]
    assert pid == process.pid
    lines = output.decode().splitlines()
    assert any(line.startswith("[") for line in lines), repr(output)
    result = next(json.loads(line) for line in lines if line.startswith("["))
    assert result == [str(tmp_path.resolve()), "from-parent", [True] * 3, True, True, False]
    assert "stderr-probe" in lines
    assert "input=pty-input" in lines


def test_pty_spawn_closes_both_fds_on_launch_failure(monkeypatch):
    fds = os.openpty()
    monkeypatch.setattr(terminal.os, "openpty", lambda: fds)

    def fail(*args, **kwargs):
        raise OSError("synthetic spawn failure")

    monkeypatch.setattr(terminal.subprocess, "Popen", fail)
    with pytest.raises(OSError, match="synthetic spawn failure"):
        asyncio.run(terminal._spawn_pty_process(["unused"], "/tmp", {}))
    for fd in fds:
        with pytest.raises(OSError):
            os.fstat(fd)
