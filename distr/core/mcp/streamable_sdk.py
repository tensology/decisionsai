"""Optional MCP Python SDK streamable HTTP session (requires ``mcp`` package + asyncio thread)."""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
from contextlib import asynccontextmanager
from typing import Any

logger = logging.getLogger(__name__)


@asynccontextmanager
async def _http_transport(url: str, headers: dict[str, str]):
    from mcp.client.streamable_http import streamable_http_client

    if "http_client" in inspect.signature(streamable_http_client).parameters:
        import httpx

        async with httpx.AsyncClient(headers=headers, timeout=60.0) as client:
            async with streamable_http_client(url, http_client=client) as streams:
                yield streams
    else:
        # Older SDKs accepted headers directly. Never retry without credentials.
        async with streamable_http_client(url, headers=headers) as streams:
            yield streams


def mcp_sdk_available() -> bool:
    try:
        from mcp.client.streamable_http import streamable_http_client  # noqa: F401

        return True
    except ImportError:
        return False


class StreamableSdkSession:
    """Runs ``ClientSession`` over ``streamable_http_client`` in a dedicated event-loop thread."""

    def __init__(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        protocol: str = "",
    ) -> None:
        self._url = url
        self._headers = dict(headers or {})
        self._protocol = (protocol or "").strip()
        if self._protocol and not any(k.lower() == "mcp-protocol-version" for k in self._headers):
            # SEP-2243: advertise negotiated protocol version on streamable HTTP requests.
            self._headers["MCP-Protocol-Version"] = self._protocol
        self._loop = asyncio.new_event_loop()
        self._thread: threading.Thread | None = None
        self._stop_evt: asyncio.Event | None = None
        self._session: Any = None
        self._ready = threading.Event()
        self._start_error: BaseException | None = None

    def start(self, *, timeout: float = 60.0) -> None:
        self._thread = threading.Thread(
            target=self._thread_main, name="mcp-streamable", daemon=True
        )
        self._thread.start()
        if not self._ready.wait(timeout=timeout):
            raise TimeoutError(f"MCP streamable connect timeout ({timeout}s): {self._url}")
        if self._start_error:
            raise self._start_error

    def _thread_main(self) -> None:
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._async_main())
        finally:
            try:
                pending = asyncio.all_tasks(self._loop)
                for t in pending:
                    t.cancel()
                if pending:
                    self._loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
            except Exception:
                logger.debug("MCP streamable loop cleanup", exc_info=True)
            self._loop.close()

    async def _async_main(self) -> None:
        from mcp import ClientSession

        self._stop_evt = asyncio.Event()
        try:
            async with _http_transport(self._url, self._headers) as streams:
                read_stream = streams[0]
                write_stream = streams[1]
                async with ClientSession(read_stream, write_stream) as session:
                    if self._protocol != "2026-07-28":
                        try:
                            await session.initialize()
                        except Exception as init_exc:
                            if "method not found" in str(init_exc).lower() or "-32601" in str(init_exc):
                                logger.info("MCP streamable server rejected initialize; continuing stateless")
                            else:
                                raise
                    self._session = session
                    self._ready.set()
                    await self._stop_evt.wait()
        except BaseException as e:
            self._start_error = e
            self._ready.set()
            logger.warning("MCP streamable session ended: %s", e, exc_info=True)
        finally:
            self._session = None

    def stop(self) -> None:
        if self._loop.is_running() and self._stop_evt:

            def _wake() -> None:
                if self._stop_evt and not self._stop_evt.is_set():
                    self._stop_evt.set()

            self._loop.call_soon_threadsafe(_wake)
        if self._thread:
            self._thread.join(timeout=15)
            self._thread = None

    def is_alive(self) -> bool:
        return self._session is not None

    def list_tools(self, *, timeout: float = 60.0) -> dict[str, Any]:
        session = self._session
        if session is None:
            raise BrokenPipeError("MCP streamable not connected")

        async def _run() -> dict[str, Any]:
            res = await session.list_tools()
            tools_out: list[dict[str, Any]] = []
            for t in res.tools:
                if hasattr(t, "model_dump"):
                    tools_out.append(t.model_dump(mode="json"))
                else:
                    tools_out.append(
                        {
                            "name": getattr(t, "name", ""),
                            "description": getattr(t, "description", "") or "",
                            "inputSchema": getattr(t, "inputSchema", {}) or {},
                        }
                    )
            out: dict[str, Any] = {"tools": tools_out}
            meta = getattr(res, "meta", None)
            if meta is None and hasattr(res, "model_dump"):
                dumped = res.model_dump(mode="json", by_alias=True)
                if isinstance(dumped, dict):
                    meta = dumped.get("_meta")
            if isinstance(meta, dict) and meta:
                out["_meta"] = dict(meta)
            return out

        fut = asyncio.run_coroutine_threadsafe(_run(), self._loop)
        return fut.result(timeout=timeout)

    def call_tool(
        self, name: str, arguments: dict[str, Any] | None, *, timeout: float = 60.0
    ) -> dict[str, Any]:
        session = self._session
        if session is None:
            raise BrokenPipeError("MCP streamable not connected")

        async def _run() -> dict[str, Any]:
            result = await session.call_tool(name, arguments or {})
            if hasattr(result, "model_dump"):
                return result.model_dump(mode="json")
            return {"content": getattr(result, "content", [])}

        fut = asyncio.run_coroutine_threadsafe(_run(), self._loop)
        return fut.result(timeout=timeout)
