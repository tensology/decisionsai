"""MCP connect failures use backoff and a circuit breaker instead of reconnect storms."""
from __future__ import annotations

from pathlib import Path

from hypothesis import given, strategies as st

from distr.core.mcp.client import (
    CIRCUIT_COOLDOWN_SEC,
    RECONNECT_MAX_ATTEMPTS,
    MCPClientHub,
    MCPServerSession,
    MCPTransportError,
)
from distr.core.mcp.config import MCPConfigDocument, MCPServerConfig


class _FailingHub(MCPClientHub):
    def __init__(self, tmp_path: Path):
        super().__init__(config_path=tmp_path / "mcp_config.json")
        self.connect_attempts = 0

    def _connect_once(self, sess: MCPServerSession, cfg: MCPServerConfig) -> None:
        self.connect_attempts += 1
        raise MCPTransportError("composio connect refused")


def _composio_cfg() -> MCPServerConfig:
    return MCPServerConfig(
        name="composio",
        transport="streamable_http",
        url="https://connect.composio.dev/mcp",
    )


def test_failed_composio_connect_is_cached_and_not_retried_immediately(tmp_path, monkeypatch):
    hub = MCPClientHub(config_path=tmp_path / "mcp.json")
    attempts = {"n": 0}

    def boom(self, cfg):
        attempts["n"] += 1
        raise MCPTransportError("composio 401")

    monkeypatch.setattr(MCPServerSession, "connect_sse", boom)
    hub.apply_document(MCPConfigDocument(servers=(_composio_cfg(),)))
    assert attempts["n"] == 1
    sess = hub.get_session("composio")
    assert sess is not None
    assert sess.is_connected() is False
    assert "composio 401" in sess.last_connect_error

    hub.tick_reconnect(now=sess.next_retry_monotonic - 0.1)
    assert attempts["n"] == 1

    try:
        hub.call_tool("composio", "COMPOSIO_SEARCH_TOOLS", {})
        raised = False
    except MCPTransportError as exc:
        raised = True
        assert "not connected" in str(exc).lower() or "unavailable" in str(exc).lower()
        assert "composio 401" in str(exc)
    assert raised is True


def test_reconnect_storm_opens_circuit_after_max_failures(tmp_path, monkeypatch):
    hub = MCPClientHub(config_path=tmp_path / "mcp.json")
    attempts = {"n": 0}

    def boom(self, cfg):
        attempts["n"] += 1
        raise MCPTransportError("composio down")

    monkeypatch.setattr(MCPServerSession, "connect_sse", boom)
    hub.apply_document(MCPConfigDocument(servers=(_composio_cfg(),)))
    sess = hub.get_session("composio")
    assert sess is not None

    now = sess.next_retry_monotonic
    for _ in range(RECONNECT_MAX_ATTEMPTS - 1):
        hub.tick_reconnect(now=now)
        now = sess.next_retry_monotonic + 0.01

    assert attempts["n"] == RECONNECT_MAX_ATTEMPTS
    assert sess.circuit_open()
    assert sess.can_retry(sess.circuit_open_until - 1.0) is False

    hub.tick_reconnect(now=sess.circuit_open_until - 1.0)
    assert attempts["n"] == RECONNECT_MAX_ATTEMPTS

    # After cooldown the circuit half-opens for one probe.
    hub.tick_reconnect(now=sess.circuit_open_until + 0.01)
    assert attempts["n"] == RECONNECT_MAX_ATTEMPTS + 1


def test_unchanged_config_reload_does_not_reset_circuit(tmp_path, monkeypatch):
    hub = MCPClientHub(config_path=tmp_path / "mcp.json")
    attempts = {"n": 0}

    def boom(self, cfg):
        attempts["n"] += 1
        raise MCPTransportError("composio down")

    monkeypatch.setattr(MCPServerSession, "connect_sse", boom)
    doc = MCPConfigDocument(servers=(_composio_cfg(),))
    hub.apply_document(doc)
    sess = hub.get_session("composio")
    assert sess is not None
    sess.reconnect_failures = RECONNECT_MAX_ATTEMPTS
    sess.circuit_open_until = 10**12
    hub.apply_document(doc)
    assert attempts["n"] == 1
    assert hub.get_session("composio") is sess


@given(failures=st.integers(min_value=1, max_value=4))
def test_backoff_grows_with_failures(failures):
    sess = MCPServerSession("composio")
    previous = 0.0
    for _ in range(failures):
        sess.note_failure("nope")
        delay = sess.next_retry_monotonic
        assert delay >= previous
        previous = delay
    assert sess.circuit_open() is False
    assert CIRCUIT_COOLDOWN_SEC >= 60.0
