"""Narrow structured cross-process RPC channel for ``BaseJumpActuator``.

Bridges the Orchestrator process (``distr.app.agent_process``) and the Qt GUI
process without:
- requiring a ``LiveDesktopPanel`` or any live S2S WebSocket session to be open,
- touching or suspending the Orchestrator's microphone (``_suspend_main_voice_for_live``
  is never called on this path),
- blocking the Qt main-thread event loop (actuation runs on a dedicated worker
  thread while Qt overlay/dialog operations marshal onto the GUI thread via a
  queued Qt signal), or
- routing through one-way text queues.

Supported structured request/response transports:
1. Queue + Shared Dict RPC (``agent_event_queue`` -> ``GuiActuatorRpcHost.handle_rpc_event``
   -> ``confirmation_results_dict[reply_key]``) used inside the running Decisions app.
2. Local ``0o600`` Unix domain socket RPC (4-byte big-endian length-prefixed UTF-8 JSON)
   for external/CLI Orchestrator processes attaching to a live GUI host.
3. Direct in-process ``BaseJumpActuator`` fallback when running headless with no separate
   GUI process.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
from pathlib import Path
import socket
import struct
import threading
import time
import uuid
from typing import Any, Callable, Mapping, Optional, Sequence

from PySide6 import QtCore, QtWidgets

from distr.core.agent.services.live.actuator import BaseJumpActuator
from distr.core.agent.services.live.flight_plan import flight_plan_manager
from distr.gui.copilot_overlay import CopilotAnnotationState, create_qt_copilot_overlay
from distr.gui.oracle.live_panel import LiveDisplayOption, format_confirmation_prompt

logger = logging.getLogger(__name__)

RPC_EVENT_NAME = "base_jump_act_rpc"
DEFAULT_ACTUATOR_RPC_SOCKET_PATH = Path.home() / ".decisions" / "cache" / "base_jump_act_rpc.sock"
_MAX_FRAME_BYTES = 16 * 1024 * 1024


def _write_framed_json(sock: socket.socket, payload: Mapping[str, Any]) -> None:
    raw = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
    if len(raw) > _MAX_FRAME_BYTES:
        raise ValueError(f"RPC frame exceeds {_MAX_FRAME_BYTES} bytes ({len(raw)})")
    sock.sendall(struct.pack(">I", len(raw)) + raw)


def _read_exact(sock: socket.socket, n: int) -> bytes:
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        piece = sock.recv(remaining)
        if not piece:
            raise ConnectionError("Unexpected EOF reading BaseJumpActuator RPC frame")
        chunks.append(piece)
        remaining -= len(piece)
    return b"".join(chunks)


def _read_framed_json(sock: socket.socket) -> dict[str, Any]:
    hdr = _read_exact(sock, 4)
    (size,) = struct.unpack(">I", hdr)
    if size <= 0 or size > _MAX_FRAME_BYTES:
        raise ValueError(f"Invalid BaseJumpActuator RPC frame size: {size}")
    body = _read_exact(sock, size)
    decoded = json.loads(body.decode("utf-8"))
    if not isinstance(decoded, dict):
        raise ValueError("BaseJumpActuator RPC payload must decode to a JSON object")
    return decoded


class GuiActuatorRpcHost(QtCore.QObject):
    """Qt GUI-process RPC host servicing ``base_jump_act`` without blocking the Qt loop.

    Never opens a live S2S socket, never requires ``LiveDesktopPanel``, and never
    calls ``_suspend_main_voice_for_live()``.
    """

    _gui_call = QtCore.Signal(object)

    def __init__(
        self,
        parent: Optional[QtCore.QObject] = None,
        *,
        actuator: Optional[BaseJumpActuator] = None,
        actuator_factory: Optional[Callable[..., BaseJumpActuator]] = None,
        overlay_factory: Optional[Callable[..., Any]] = None,
        confirm_on_gui: Optional[Callable[[str, Mapping[str, Any], Any], bool]] = None,
        confirm_timeout_s: float = 15.0,
        auto_warm: Optional[bool] = None,
    ) -> None:
        super().__init__(parent)
        self._gui_call.connect(self._run_on_gui_thread, QtCore.Qt.ConnectionType.QueuedConnection)
        self._overlay_factory = overlay_factory if overlay_factory is not None else create_qt_copilot_overlay
        self._custom_confirm_on_gui = confirm_on_gui
        self._confirm_timeout_s = max(0.5, float(confirm_timeout_s))
        self._overlay_widgets: list[Any] = []
        self._overlay_bounds_key: Optional[tuple[Any, ...]] = None
        self._lock = threading.Lock()
        self._closed = False
        self._requests_handled = 0

        self.annotation_state = (
            actuator.annotation_state
            if actuator is not None
            else CopilotAnnotationState()
        )
        if actuator is not None:
            self._actuator = actuator
            if getattr(self._actuator, "_on_ensure_overlay", None) is None:
                self._actuator._on_ensure_overlay = self._request_ensure_overlay
            if getattr(self._actuator, "_confirm_action", None) is None:
                self._actuator._confirm_action = self._confirm_action_from_worker
        elif actuator_factory is not None:
            self._actuator = actuator_factory(
                annotation_state=self.annotation_state,
                on_ensure_overlay=self._request_ensure_overlay,
                confirm_action=self._confirm_action_from_worker,
            )
        else:
            self._actuator = BaseJumpActuator(
                annotation_state=self.annotation_state,
                on_ensure_overlay=self._request_ensure_overlay,
                confirm_action=self._confirm_action_from_worker,
            )

        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="base-jump-actuator-rpc")
        should_warm = (
            bool(auto_warm)
            if auto_warm is not None
            else (
                actuator is None
                and actuator_factory is None
                and os.environ.get("QT_QPA_PLATFORM", "").strip().lower() != "offscreen"
            )
        )
        if should_warm and hasattr(self._actuator, "warm"):
            self._executor.submit(self._actuator.warm)
        self._unix_server_sock: Optional[socket.socket] = None
        self._unix_server_thread: Optional[threading.Thread] = None
        self._unix_socket_path: Optional[Path] = None

    @property
    def actuator(self) -> BaseJumpActuator:
        return self._actuator

    @property
    def requests_handled(self) -> int:
        with self._lock:
            return self._requests_handled

    def _on_gui_thread(self) -> bool:
        app = QtWidgets.QApplication.instance()
        if app is None:
            return True
        return QtCore.QThread.currentThread() == app.thread()

    @QtCore.Slot(object)
    def _run_on_gui_thread(self, fn: Any) -> None:
        if callable(fn):
            try:
                fn()
            except Exception as exc:
                logger.debug("GuiActuatorRpcHost GUI callback error: %s", exc, exc_info=True)

    def _invoke_on_gui_sync(self, fn: Callable[[], Any], *, timeout_s: float = 5.0) -> Any:
        """Marshal ``fn`` onto the Qt main thread and wait on the worker thread without deadlocking Qt."""
        if self._on_gui_thread():
            return fn()
        done = threading.Event()
        box: dict[str, Any] = {}

        def _wrapped() -> None:
            try:
                box["value"] = fn()
            except BaseException as exc:
                box["error"] = exc
            finally:
                done.set()

        self._gui_call.emit(_wrapped)
        if not done.wait(timeout=max(0.1, float(timeout_s))):
            raise TimeoutError("Timed out waiting for Qt main-thread callback")
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def _request_ensure_overlay(
        self,
        display_bounds: tuple[int, int, int, int],
        displays: Sequence[LiveDisplayOption],
    ) -> None:
        """Ensure click-through co-pilot overlays exist on the Qt main thread (non-blocking fire-and-forget)."""
        if self._closed or self._overlay_factory is False:
            return

        def _create() -> None:
            if self._closed:
                return
            per_disp = [
                (int(d.x), int(d.y), int(d.width), int(d.height))
                for d in (displays or ())
                if int(getattr(d, "width", 0)) > 0 and int(getattr(d, "height", 0)) > 0
            ]
            targets = per_disp or [tuple(int(v) for v in display_bounds)]
            key = tuple(targets)
            if self._overlay_widgets and self._overlay_bounds_key == key:
                for w in self._overlay_widgets:
                    try:
                        if hasattr(w, "show") and not w.isVisible():
                            w.show()
                    except Exception:
                        pass
                return
            self._close_overlays_on_gui()
            created: list[Any] = []
            for b in targets:
                try:
                    w = self._overlay_factory(self.annotation_state, display_bounds=b)
                except TypeError:
                    w = self._overlay_factory(self.annotation_state)
                if w is not None:
                    if hasattr(w, "show"):
                        w.show()
                    if hasattr(w, "ensure_pinned"):
                        w.ensure_pinned()
                    created.append(w)
            self._overlay_widgets = created
            self._overlay_bounds_key = key if created else None

        if self._on_gui_thread():
            _create()
        else:
            self._gui_call.emit(_create)

    def _close_overlays_on_gui(self) -> None:
        widgets = list(self._overlay_widgets)
        self._overlay_widgets = []
        self._overlay_bounds_key = None
        for w in widgets:
            try:
                if hasattr(w, "close"):
                    w.close()
                elif hasattr(w, "hide"):
                    w.hide()
            except Exception:
                pass

    def _confirm_action_from_worker(self, tool_name: str, args: Mapping[str, Any], verdict: Any) -> bool:
        """Default-deny risky-action confirmation marshaled onto the Qt main thread."""
        if self._custom_confirm_on_gui is not None:
            try:
                return bool(
                    self._invoke_on_gui_sync(
                        lambda: bool(self._custom_confirm_on_gui(tool_name, args, verdict)),
                        timeout_s=self._confirm_timeout_s,
                    )
                )
            except Exception:
                return False

        # In headless/offscreen Qt environments without an interactive confirmation handler, default-deny cleanly.
        if os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen":
            return False

        def _prompt() -> bool:
            reason = str(getattr(verdict, "reason", "") or "confirm_required")
            summary = format_confirmation_prompt(tool_name, dict(args), reason)
            box = QtWidgets.QMessageBox()
            box.setWindowTitle("Decisions Screen Action Confirmation")
            box.setIcon(QtWidgets.QMessageBox.Icon.Question)
            box.setText(summary)
            allow_btn = box.addButton("Allow once", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
            deny_btn = box.addButton("Deny", QtWidgets.QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(deny_btn)
            box.setEscapeButton(deny_btn)
            QtCore.QTimer.singleShot(int(self._confirm_timeout_s * 1000), box.reject)
            box.exec()
            return box.clickedButton() is allow_btn

        try:
            return bool(self._invoke_on_gui_sync(_prompt, timeout_s=self._confirm_timeout_s + 1.0))
        except Exception:
            return False

    def execute_request_sync(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Execute a structured RPC request synchronously on a worker thread (never call directly on Qt thread)."""
        req_id = str(request.get("request_id") or uuid.uuid4().hex)
        method = str(request.get("method") or "act").strip().lower()
        params = dict(request.get("params") or {})
        try:
            if method == "ping":
                res = {
                    "ok": True,
                    "status": "pong",
                    "gui_pid": os.getpid(),
                    "mic_touched": False,
                    "live_socket_open": False,
                }
            elif method == "warm":
                res = self._actuator.warm()
            elif method == "interrupt":
                self._actuator.interrupt(reason=str(params.get("reason") or "rpc_interrupt"))
                res = {"ok": True, "status": "interrupted"}
            elif method == "export_run":
                out_path = self._actuator.export_run(
                    str(params.get("run_id") or ""),
                    output_path=params.get("output_path"),
                    format=str(params.get("format") or "json"),
                    embed_frames=bool(params.get("embed_frames", True)),
                )
                res = {
                    "ok": out_path is not None,
                    "output_path": str(out_path) if out_path is not None else None,
                }
            elif method == "act":
                res = self._actuator.act_sync(
                    run_id=str(params.get("run_id") or ""),
                    goal=params.get("goal"),
                    step=dict(params.get("step") or {}),
                    verify_condition=str(params.get("verify_condition") or ""),
                    request_frame=bool(params.get("request_frame", False)),
                )
            elif method == "act_batch":
                res = self._actuator.act_batch_sync(
                    run_id=str(params.get("run_id") or ""),
                    goal=params.get("goal"),
                    steps=list(params.get("steps") or []),
                    verify_condition=str(params.get("verify_condition") or ""),
                    request_frame=bool(params.get("request_frame", False)),
                    stop_on_error=bool(params.get("stop_on_error", True)),
                )
            elif method == "flight_start":
                res = flight_plan_manager.start_plan(
                    dict(params.get("plan") or params),
                    actuator=self._actuator,
                )
            elif method == "flight_status":
                res = flight_plan_manager.status(params.get("plan_id"))
            elif method == "flight_pause":
                res = flight_plan_manager.pause_plan(
                    params.get("plan_id"),
                    reason=str(params.get("reason") or "rpc_pause"),
                )
            elif method == "flight_resume":
                res = flight_plan_manager.resume_plan(
                    params.get("plan_id"),
                    reason=str(params.get("reason") or "rpc_resume"),
                )
            elif method == "flight_stop":
                pid = params.get("plan_id")
                reason = str(params.get("reason") or "rpc_stop")
                res = (
                    flight_plan_manager.stop_plan(str(pid), reason=reason)
                    if pid
                    else flight_plan_manager.stop_all(reason=reason)
                )
            else:
                res = {
                    "ok": False,
                    "status": "refused_goal_violation",
                    "error": f"Unsupported BaseJumpActuator RPC method: {method!r}",
                }
            with self._lock:
                self._requests_handled += 1
            return {
                "request_id": req_id,
                "rpc_ok": True,
                "result": res,
            }
        except Exception as exc:
            logger.warning("GuiActuatorRpcHost request %s (%s) failed: %s", req_id, method, exc, exc_info=True)
            return {
                "request_id": req_id,
                "rpc_ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "result": {
                    "ok": False,
                    "status": "acted_unverified",
                    "targeting_source": "fallback",
                    "match_status": "missing",
                    "located_target": None,
                    "candidates": [],
                    "post_state": {
                        "window_owner": "",
                        "window_title": "",
                        "visual_changed": False,
                        "goal_verified": "no",
                        "detail": f"RPC execution error: {type(exc).__name__}: {exc}",
                    },
                },
            }

    def handle_rpc_event(self, payload: Mapping[str, Any], results_dict: Any) -> None:
        """Non-blocking Qt-main-thread entrypoint for ``('base_jump_act_rpc', payload)`` queue events.

        Dispatches execution immediately to the background worker thread and writes
        the structured reply into ``results_dict[reply_key]`` when done.
        """
        if self._closed:
            return
        req_copy = dict(payload or {})
        reply_key = str(req_copy.get("reply_key") or "").strip()
        if not reply_key or results_dict is None:
            logger.warning("GuiActuatorRpcHost dropped RPC event missing reply_key or results_dict")
            return

        def _job() -> None:
            envelope = self.execute_request_sync(req_copy)
            try:
                results_dict[reply_key] = envelope
            except Exception as exc:
                logger.warning("GuiActuatorRpcHost could not store reply %s: %s", reply_key, exc)

        self._executor.submit(_job)

    def start_unix_server(self, socket_path: Optional[Path | str] = None) -> Path:
        """Start a ``0o600`` local Unix domain socket RPC server for cross-process calls."""
        target_path = Path(socket_path) if socket_path is not None else DEFAULT_ACTUATOR_RPC_SOCKET_PATH
        target_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(target_path.parent, 0o700)
        except OSError:
            pass
        if target_path.exists():
            try:
                target_path.unlink()
            except OSError:
                pass

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(target_path))
        try:
            os.chmod(target_path, 0o600)
        except OSError:
            pass
        srv.listen(8)
        srv.settimeout(0.25)
        self._unix_server_sock = srv
        self._unix_socket_path = target_path

        def _accept_loop() -> None:
            while not self._closed and self._unix_server_sock is srv:
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                self._executor.submit(self._handle_unix_client, conn)

        t = threading.Thread(target=_accept_loop, name="base-jump-actuator-unix-rpc", daemon=True)
        self._unix_server_thread = t
        t.start()
        return target_path

    def _handle_unix_client(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(60.0)
            try:
                req = _read_framed_json(conn)
                resp = self.execute_request_sync(req)
                _write_framed_json(conn, resp)
            except Exception as exc:
                logger.debug("GuiActuatorRpcHost unix client error: %s", exc)

    def stop_unix_server(self) -> None:
        srv = self._unix_server_sock
        self._unix_server_sock = None
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        t = self._unix_server_thread
        self._unix_server_thread = None
        if t is not None and t.is_alive() and threading.current_thread() is not t:
            t.join(timeout=1.0)
        p = self._unix_socket_path
        self._unix_socket_path = None
        if p is not None and p.exists():
            try:
                p.unlink()
            except OSError:
                pass

    def close(self) -> None:
        self._closed = True
        self.stop_unix_server()
        try:
            if hasattr(self._actuator, "close"):
                self._actuator.close()
        except Exception:
            pass
        if self._on_gui_thread():
            self._close_overlays_on_gui()
        else:
            try:
                self._invoke_on_gui_sync(self._close_overlays_on_gui, timeout_s=1.5)
            except Exception:
                pass
        self._executor.shutdown(wait=False, cancel_futures=True)


class ActuatorRpcClient:
    """Agent-process RPC client for ``base_jump_act``.

    Routes structured requests across the OS process boundary to ``GuiActuatorRpcHost``
    via either ``(event_queue, confirmation_results_dict)`` or a ``0o600`` Unix domain
    socket, with an optional direct socket-free ``BaseJumpActuator`` fallback when
    running headless outside the Qt GUI app.
    """

    def __init__(
        self,
        *,
        event_queue: Any = None,
        confirmation_results_dict: Any = None,
        socket_path: Optional[Path | str] = None,
        inprocess_actuator: Optional[BaseJumpActuator] = None,
        allow_inprocess_fallback: bool = True,
        default_timeout_s: float = 45.0,
    ) -> None:
        self._event_queue = event_queue
        self._results_dict = confirmation_results_dict
        self._socket_path = Path(socket_path) if socket_path is not None else None
        self._inprocess_actuator = inprocess_actuator
        self._allow_inprocess_fallback = bool(allow_inprocess_fallback)
        self._default_timeout_s = max(0.5, float(default_timeout_s))
        self._lock = threading.Lock()

    def _get_or_create_inprocess_actuator(self) -> BaseJumpActuator:
        with self._lock:
            if self._inprocess_actuator is None:
                self._inprocess_actuator = BaseJumpActuator()
            return self._inprocess_actuator

    def _resolve_unix_socket(self) -> Optional[Path]:
        cand = self._socket_path if self._socket_path is not None else DEFAULT_ACTUATOR_RPC_SOCKET_PATH
        if cand.exists():
            return cand
        return None

    def _call_via_unix_socket(
        self,
        sock_path: Path,
        request_envelope: Mapping[str, Any],
        timeout_s: float,
    ) -> dict[str, Any]:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
            cli.settimeout(timeout_s)
            cli.connect(str(sock_path))
            _write_framed_json(cli, request_envelope)
            envelope = _read_framed_json(cli)
        res = envelope.get("result")
        if isinstance(res, dict):
            return res
        raise RuntimeError(str(envelope.get("error") or "Invalid RPC response from GuiActuatorRpcHost"))

    async def request_async(
        self,
        method: str,
        params: Mapping[str, Any],
        *,
        timeout_s: Optional[float] = None,
    ) -> dict[str, Any]:
        eff_timeout = max(0.2, float(timeout_s if timeout_s is not None else self._default_timeout_s))
        req_id = uuid.uuid4().hex
        reply_key = f"{RPC_EVENT_NAME}:{req_id}"
        envelope = {
            "request_id": req_id,
            "reply_key": reply_key,
            "method": method,
            "params": dict(params),
        }

        # 1) Primary cross-process RPC channel inside Decisions app (agent_process <-> GUI process)
        if self._event_queue is not None and self._results_dict is not None:
            self._event_queue.put((RPC_EVENT_NAME, envelope))
            deadline = time.monotonic() + eff_timeout
            try:
                while time.monotonic() < deadline:
                    if reply_key in self._results_dict:
                        resp_env = self._results_dict.pop(reply_key, None)
                        if isinstance(resp_env, Mapping) and isinstance(resp_env.get("result"), Mapping):
                            return dict(resp_env["result"])
                        raise RuntimeError(str((resp_env or {}).get("error") or "Malformed actuator RPC reply"))
                    await asyncio.sleep(0.012)
                raise TimeoutError(f"Timed out after {eff_timeout:.1f}s waiting for GUI BaseJumpActuator RPC reply")
            finally:
                try:
                    if reply_key in self._results_dict:
                        self._results_dict.pop(reply_key, None)
                except Exception:
                    pass

        # 2a) Explicit Unix domain socket path when configured
        if self._socket_path is not None:
            sock_path = self._resolve_unix_socket()
            if sock_path is not None:
                try:
                    return await asyncio.to_thread(self._call_via_unix_socket, sock_path, envelope, eff_timeout)
                except OSError:
                    if not self._allow_inprocess_fallback and self._inprocess_actuator is None:
                        raise

        # 2b) Explicitly injected in-process BaseJumpActuator (never shadowed by a global default socket)
        if self._inprocess_actuator is None:
            sock_path = self._resolve_unix_socket()
            if sock_path is not None:
                try:
                    return await asyncio.to_thread(self._call_via_unix_socket, sock_path, envelope, eff_timeout)
                except OSError:
                    pass

        # 3) Direct socket-free BaseJumpActuator when injected or running standalone/headless
        if self._inprocess_actuator is not None or self._allow_inprocess_fallback:
            act = self._get_or_create_inprocess_actuator()
            if method == "act":
                return await act.act(
                    run_id=str(params.get("run_id") or ""),
                    goal=params.get("goal"),
                    step=dict(params.get("step") or {}),
                    verify_condition=str(params.get("verify_condition") or ""),
                    request_frame=bool(params.get("request_frame", False)),
                )
            if method == "act_batch":
                return await act.act_batch(
                    run_id=str(params.get("run_id") or ""),
                    goal=params.get("goal"),
                    steps=list(params.get("steps") or []),
                    verify_condition=str(params.get("verify_condition") or ""),
                    request_frame=bool(params.get("request_frame", False)),
                    stop_on_error=bool(params.get("stop_on_error", True)),
                )
            if method == "flight_start":
                return flight_plan_manager.start_plan(dict(params.get("plan") or params), actuator=act)
            if method == "flight_status":
                return flight_plan_manager.status(params.get("plan_id"))
            if method == "flight_pause":
                return flight_plan_manager.pause_plan(params.get("plan_id"), reason=str(params.get("reason") or "rpc_pause"))
            if method == "flight_resume":
                return flight_plan_manager.resume_plan(params.get("plan_id"), reason=str(params.get("reason") or "rpc_resume"))
            if method == "flight_stop":
                pid = params.get("plan_id")
                reason = str(params.get("reason") or "rpc_stop")
                return flight_plan_manager.stop_plan(str(pid), reason=reason) if pid else flight_plan_manager.stop_all(reason=reason)
            if method == "ping":
                return {"ok": True, "status": "pong", "inprocess": True, "mic_touched": False, "live_socket_open": False}
            if method == "warm":
                return await asyncio.to_thread(act.warm)
            if method == "interrupt":
                act.interrupt(reason=str(params.get("reason") or "rpc_interrupt"))
                return {"ok": True, "status": "interrupted"}
            if method == "export_run":
                out = await asyncio.to_thread(
                    act.export_run,
                    str(params.get("run_id") or ""),
                    params.get("output_path"),
                    format=str(params.get("format") or "json"),
                    embed_frames=bool(params.get("embed_frames", True)),
                )
                return {"ok": out is not None, "output_path": str(out) if out is not None else None}

        raise RuntimeError("No BaseJumpActuator RPC transport available (GUI queue/socket unreachable and fallback disabled).")

    def request_sync(
        self,
        method: str,
        params: Mapping[str, Any],
        *,
        timeout_s: Optional[float] = None,
    ) -> dict[str, Any]:
        eff_timeout = max(0.2, float(timeout_s if timeout_s is not None else self._default_timeout_s))
        req_id = uuid.uuid4().hex
        reply_key = f"{RPC_EVENT_NAME}:{req_id}"
        envelope = {
            "request_id": req_id,
            "reply_key": reply_key,
            "method": method,
            "params": dict(params),
        }

        if self._event_queue is not None and self._results_dict is not None:
            self._event_queue.put((RPC_EVENT_NAME, envelope))
            deadline = time.monotonic() + eff_timeout
            try:
                while time.monotonic() < deadline:
                    if reply_key in self._results_dict:
                        resp_env = self._results_dict.pop(reply_key, None)
                        if isinstance(resp_env, Mapping) and isinstance(resp_env.get("result"), Mapping):
                            return dict(resp_env["result"])
                        raise RuntimeError(str((resp_env or {}).get("error") or "Malformed actuator RPC reply"))
                    time.sleep(0.012)
                raise TimeoutError(f"Timed out after {eff_timeout:.1f}s waiting for GUI BaseJumpActuator RPC reply")
            finally:
                try:
                    if reply_key in self._results_dict:
                        self._results_dict.pop(reply_key, None)
                except Exception:
                    pass

        if self._socket_path is not None:
            sock_path = self._resolve_unix_socket()
            if sock_path is not None:
                try:
                    return self._call_via_unix_socket(sock_path, envelope, eff_timeout)
                except OSError:
                    if not self._allow_inprocess_fallback and self._inprocess_actuator is None:
                        raise

        if self._inprocess_actuator is None:
            sock_path = self._resolve_unix_socket()
            if sock_path is not None:
                try:
                    return self._call_via_unix_socket(sock_path, envelope, eff_timeout)
                except OSError:
                    pass

        if self._inprocess_actuator is not None or self._allow_inprocess_fallback:
            act = self._get_or_create_inprocess_actuator()
            if method == "act":
                return act.act_sync(
                    run_id=str(params.get("run_id") or ""),
                    goal=params.get("goal"),
                    step=dict(params.get("step") or {}),
                    verify_condition=str(params.get("verify_condition") or ""),
                    request_frame=bool(params.get("request_frame", False)),
                )
            if method == "act_batch":
                return act.act_batch_sync(
                    run_id=str(params.get("run_id") or ""),
                    goal=params.get("goal"),
                    steps=list(params.get("steps") or []),
                    verify_condition=str(params.get("verify_condition") or ""),
                    request_frame=bool(params.get("request_frame", False)),
                    stop_on_error=bool(params.get("stop_on_error", True)),
                )
            if method == "flight_start":
                return flight_plan_manager.start_plan(dict(params.get("plan") or params), actuator=act)
            if method == "flight_status":
                return flight_plan_manager.status(params.get("plan_id"))
            if method == "flight_pause":
                return flight_plan_manager.pause_plan(params.get("plan_id"), reason=str(params.get("reason") or "rpc_pause"))
            if method == "flight_resume":
                return flight_plan_manager.resume_plan(params.get("plan_id"), reason=str(params.get("reason") or "rpc_resume"))
            if method == "flight_stop":
                pid = params.get("plan_id")
                reason = str(params.get("reason") or "rpc_stop")
                return flight_plan_manager.stop_plan(str(pid), reason=reason) if pid else flight_plan_manager.stop_all(reason=reason)
            if method == "ping":
                return {"ok": True, "status": "pong", "inprocess": True, "mic_touched": False, "live_socket_open": False}
            if method == "warm":
                return act.warm()
            if method == "interrupt":
                act.interrupt(reason=str(params.get("reason") or "rpc_interrupt"))
                return {"ok": True, "status": "interrupted"}
            if method == "export_run":
                out = act.export_run(
                    str(params.get("run_id") or ""),
                    output_path=params.get("output_path"),
                    format=str(params.get("format") or "json"),
                    embed_frames=bool(params.get("embed_frames", True)),
                )
                return {"ok": out is not None, "output_path": str(out) if out is not None else None}

        raise RuntimeError("No BaseJumpActuator RPC transport available (GUI queue/socket unreachable and fallback disabled).")

    async def act_async(
        self,
        *,
        run_id: str,
        goal: Mapping[str, Any],
        step: Mapping[str, Any],
        verify_condition: str = "",
        request_frame: bool = False,
        timeout_s: Optional[float] = None,
    ) -> dict[str, Any]:
        return await self.request_async(
            "act",
            {
                "run_id": run_id,
                "goal": dict(goal),
                "step": dict(step),
                "verify_condition": verify_condition,
                "request_frame": bool(request_frame),
            },
            timeout_s=timeout_s,
        )

    def act(
        self,
        *,
        run_id: str,
        goal: Mapping[str, Any],
        step: Mapping[str, Any],
        verify_condition: str = "",
        request_frame: bool = False,
        timeout_s: Optional[float] = None,
    ) -> dict[str, Any]:
        return self.request_sync(
            "act",
            {
                "run_id": run_id,
                "goal": dict(goal),
                "step": dict(step),
                "verify_condition": verify_condition,
                "request_frame": bool(request_frame),
            },
            timeout_s=timeout_s,
        )

    async def act_batch_async(
        self,
        *,
        run_id: str,
        goal: Mapping[str, Any],
        steps: Sequence[Mapping[str, Any]],
        verify_condition: str = "",
        request_frame: bool = False,
        stop_on_error: bool = True,
        timeout_s: Optional[float] = None,
    ) -> dict[str, Any]:
        return await self.request_async(
            "act_batch",
            {
                "run_id": run_id,
                "goal": dict(goal),
                "steps": [dict(s) for s in steps],
                "verify_condition": verify_condition,
                "request_frame": bool(request_frame),
                "stop_on_error": bool(stop_on_error),
            },
            timeout_s=timeout_s,
        )

    def act_batch(
        self,
        *,
        run_id: str,
        goal: Mapping[str, Any],
        steps: Sequence[Mapping[str, Any]],
        verify_condition: str = "",
        request_frame: bool = False,
        stop_on_error: bool = True,
        timeout_s: Optional[float] = None,
    ) -> dict[str, Any]:
        return self.request_sync(
            "act_batch",
            {
                "run_id": run_id,
                "goal": dict(goal),
                "steps": [dict(s) for s in steps],
                "verify_condition": verify_condition,
                "request_frame": bool(request_frame),
                "stop_on_error": bool(stop_on_error),
            },
            timeout_s=timeout_s,
        )


__all__ = [
    "ActuatorRpcClient",
    "DEFAULT_ACTUATOR_RPC_SOCKET_PATH",
    "GuiActuatorRpcHost",
    "RPC_EVENT_NAME",
]
