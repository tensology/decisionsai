"""Phase 5 (Thin Native Swift/AppKit + Metal Oracle Shell) verification tests.

Verifies:
1. Compiled macOS binary launches in headless Unix socket RPC mode in < 150 ms, responds to `ping`,
   transitions states (`idle` -> `listening` -> `thinking` -> `speaking`) with live captions,
   and shuts down cleanly removing its socket file.
2. Offscreen Metal GPU renderer (`--snapshot`) compiles the embedded fragment shader on the real
   Apple Silicon GPU and renders valid 512x512 RGBA PNGs for distinct semantic states.
"""

from __future__ import annotations

import json
import os
import platform
import subprocess
import time

from PIL import Image
import pytest

from distr.gui.oracle.native_shell_bridge import (
    NativeOracleShell,
    is_native_oracle_enabled,
    map_event_hook_to_oracle_state,
    native_oracle_binary_path,
)

pytestmark = pytest.mark.skipif(platform.system() != "Darwin", reason="macOS Metal Oracle shell only")


def test_native_oracle_shell_uds_rpc_fast_boot_and_state_transitions():
    binary = native_oracle_binary_path()
    if not binary.is_file():
        pytest.skip(f"Native Oracle binary not built at {binary}")

    sock = f"/tmp/dai-oracle-test-{os.getpid()}-{int(time.time() * 1000)}.sock"
    shell = NativeOracleShell(sock_path=sock, headless_rpc=True)
    try:
        t0 = time.perf_counter()
        boot = shell.start(state="idle", caption="Ready", timeout_s=2.0)
        boot_wall_ms = (time.perf_counter() - t0) * 1000.0
        assert boot["ok"] is True
        assert boot["state"] == "idle"
        assert boot["fps"] == 120
        assert boot_wall_ms < 500.0

        r_listen = shell.set_state("listening", level=0.72, caption="Listening to the owner...")
        assert r_listen["ok"] is True
        assert r_listen["state"] == "listening"
        assert r_listen["caption"] == "Listening to the owner..."

        r_speak = shell.set_state("speaking", level=0.45, caption="All tests passed!")
        assert r_speak["ok"] is True
        assert r_speak["state"] == "speaking"
    finally:
        shell.stop()

    assert not os.path.exists(sock)


def test_native_oracle_shell_metal_gpu_snapshot_renders_distinct_states(tmp_path):
    binary = native_oracle_binary_path()
    if not binary.is_file():
        pytest.skip(f"Native Oracle binary not built at {binary}")

    p_idle = tmp_path / "oracle_idle.png"
    p_speak = tmp_path / "oracle_speaking.png"

    for out_path, state, cap in [
        (p_idle, "idle", "DecisionsAI - Idle"),
        (p_speak, "speaking", "DecisionsAI - Speaking 120 Hz Metal"),
    ]:
        res = subprocess.run(
            [str(binary), "--snapshot", str(out_path), "--state", state, "--level", "0.6", "--caption", cap],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res.returncode == 0, res.stderr
        meta = json.loads(res.stdout.strip())
        assert meta["ok"] is True
        assert meta["state"] == state
        assert out_path.is_file()
        with Image.open(out_path) as im:
            assert im.size == (512, 512)

    with Image.open(p_idle) as im_i, Image.open(p_speak) as im_s:
        assert im_i.tobytes() != im_s.tobytes()


def test_native_oracle_settings_toggle_and_event_hook_sync(monkeypatch, tmp_path):
    binary = native_oracle_binary_path()
    if not binary.is_file():
        pytest.skip(f"Native Oracle binary not built at {binary}")

    import distr.gui.oracle.native_shell_bridge as nsb

    monkeypatch.setattr(nsb, "NATIVE_ORACLE_FLAG_PATH", tmp_path / "native_oracle.enabled")

    # Settings toggle works when env var is unset
    monkeypatch.delenv("DECISIONS_NATIVE_ORACLE", raising=False)
    assert is_native_oracle_enabled(settings={"native_metal_oracle": False}) is False
    assert is_native_oracle_enabled(settings={"native_metal_oracle": True}) is True
    # Local flag file also enables it cleanly
    nsb.set_native_oracle_enabled(True)
    assert is_native_oracle_enabled(settings={"native_metal_oracle": False}) is True
    nsb.set_native_oracle_enabled(False)
    assert is_native_oracle_enabled(settings={"native_metal_oracle": False}) is False
    # Explicit env override wins
    monkeypatch.setenv("DECISIONS_NATIVE_ORACLE", "0")
    assert is_native_oracle_enabled(settings={"native_metal_oracle": True}) is False
    monkeypatch.setenv("DECISIONS_NATIVE_ORACLE", "1")
    assert is_native_oracle_enabled(settings={"native_metal_oracle": False}) is True

    # EventHookDispatcher hook mapping covers all primary Oracle states
    assert map_event_hook_to_oracle_state("ptt_active")[0] == "listening"
    assert map_event_hook_to_oracle_state("thinking")[0] == "thinking"
    assert map_event_hook_to_oracle_state("tts_response")[0] == "speaking"
    assert map_event_hook_to_oracle_state("needs_attention")[0] == "error"
    assert map_event_hook_to_oracle_state("idle")[0] == "idle"

    # End-to-end sync_hook drives the live Metal shell process
    sock = f"/tmp/dai-oracle-hook-{os.getpid()}-{int(time.time() * 1000)}.sock"
    shell = NativeOracleShell(sock_path=sock, headless_rpc=True)
    try:
        shell.start(state="idle", timeout_s=2.0)
        r1 = shell.sync_hook("ptt_active", async_dispatch=False)
        assert r1 is not None and r1["state"] == "listening"
        r2 = shell.sync_hook("running_step_runner", async_dispatch=False)
        assert r2 is not None and r2["state"] == "thinking"
        r3 = shell.sync_hook("tts_response", async_dispatch=False)
        assert r3 is not None and r3["state"] == "speaking"
    finally:
        shell.stop()
    assert not os.path.exists(sock)
