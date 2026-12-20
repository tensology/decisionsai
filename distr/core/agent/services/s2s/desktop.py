"""Opt-in duplex desktop session with optional desktop control and visual responses.

The caller owns device access, permissions, and model/provider selection.
Desktop control is strictly opt-in (``allow_desktop_control=True``), gated by
``SafetyGate`` and ``desktop_acting_lease``, and immediately cancelled on
user interruption (barge-in), voice Stop, pinned display loss, or Stop.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterable, Awaitable, Callable, Mapping, Sequence
import inspect
from typing import Any

from distr.core.capture.live_frames import DisplayUnavailableError, LiveFrames
from distr.core.safety.acting_lease import ActingLeaseError, desktop_acting_lease
from distr.core.safety.commands import Command
from distr.core.safety.computer_gate import GateVerdict, SafetyGate
from distr.gui.copilot_overlay import CopilotAnnotationState
from .gemini_live_duplex import LiveDuplexEvent

_VISUAL_ONLY_TOOLS = frozenset({"annotate_screen", "clear_annotations"})
_MUTATING_DESKTOP_TOOLS = frozenset(
    {"click", "drag", "type_text", "press_keys", "scroll", "launch_app", "focus_window"}
)


def _tool_call_to_command(name: str, args: Mapping[str, Any]) -> Command:
    """Map a live desktop tool call into a SafetyGate Command."""
    tool = (name or "").strip().lower()
    if tool == "click":
        act = str(args.get("action") or "click").strip().lower()
        verb = act if act in ("click", "double_click", "right_click") else "click"
        return Command(verb=verb, args=dict(args), raw=f"{verb} {args.get('norm_x', 0)} {args.get('norm_y', 0)}")
    if tool == "drag":
        return Command(verb="drag", args=dict(args), raw="drag")
    if tool == "type_text":
        text = str(args.get("text") or "")
        return Command(verb="type", args={"text": text}, raw=f"type {text}")
    if tool == "press_keys":
        raw_keys = str(args.get("keys") or "")
        keys = [k.strip().lower() for k in raw_keys.replace("+", ",").split(",") if k.strip()]
        return Command(verb="press", args={"keys": keys}, raw=f"press {raw_keys}")
    if tool == "scroll":
        return Command(verb="scroll", args=dict(args), raw=f"scroll {args.get('direction', 'down')}")
    if tool == "launch_app":
        exe = str(args.get("executable") or "")
        return Command(verb="open", args={"text": exe}, raw=f"open {exe}")
    if tool == "focus_window":
        proc = str(args.get("process_name") or "")
        return Command(verb="focus", args={"process_name": proc}, raw=f"focus {proc}")
    if tool == "annotate_screen":
        return Command(verb="highlight", args=dict(args), raw=f"highlight {args.get('text', '')}")
    return Command(verb=tool or "unknown", args=dict(args), raw=tool or "unknown")


async def _invoke_maybe_async(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    res = fn(*args, **kwargs)
    if inspect.isawaitable(res):
        return await res
    return res


async def run_live_desktop(
    session,
    *,
    audio: AsyncIterable[bytes] | None = None,
    system_audio: AsyncIterable[bytes] | None = None,
    capture: Callable[[], Mapping[str, Any]] | None = None,
    on_event: Callable,
    interval: float = 1.0,
    pinned_display_id: int | str | None = None,
    pinned_display_ids: Sequence[int | str] | None = None,
    display_present: Callable[[int | str], bool] | None = None,
    allow_desktop_control: bool = False,
    allow_annotations: bool = True,
    tool_executor: Callable[[str, Mapping[str, Any]], Any] | None = None,
    safety_gate: SafetyGate | None = None,
    confirm_action: Callable[[str, Mapping[str, Any], GateVerdict], bool | Awaitable[bool]] | None = None,
    annotation_state: CopilotAnnotationState | None = None,
    display_bounds: Mapping[str, int] | None = None,
    interrupt_event: asyncio.Event | None = None,
    stop_signal: asyncio.Event | None = None,
) -> None:
    """Run a fresh create_live_s2s_session result until stop, disconnect or cancellation.

    audio and optional system_audio yield 16 kHz mono PCM16. capture (e.g.
    partial(capture_live_screen, resolve_rects, display_id=...)) supplies a
    sidecar image plus secure_rects in image pixels (explicit [] means checked
    and none found). If pinned_display_id disappears (via display_present,
    DisplayUnavailableError, or a mismatched display_id in capture output),
    the session stops immediately and emits a ``display_lost`` event instead of
    silently falling back to another display.

    When ``allow_desktop_control`` is True, incoming ``tool_call`` events for
    desktop actions are evaluated through ``SafetyGate``, acquire
    ``desktop_acting_lease``, preview targets on ``annotation_state``, and
    execute through ``tool_executor`` (defaulting to
    ``execute_live_desktop_tool``). Any barge-in, ``interrupt_event``,
    ``stop_command``, ``stop_signal``, or ``display_lost`` cancels in-flight
    actions immediately and releases ``desktop_acting_lease``.
    """
    if interval < 1:
        raise ValueError("Screen sampling is limited to one frame per second")
    if audio is None and system_audio is None and capture is None:
        raise ValueError("At least one live source must be enabled")

    frames = LiveFrames()
    ready = asyncio.Event()
    stop_event = asyncio.Event()
    opted_display_ids: tuple[str, ...] = tuple(
        str(d) for d in (pinned_display_ids if pinned_display_ids is not None else ([pinned_display_id] if pinned_display_id is not None else []))
    )
    gate = safety_gate or (SafetyGate(mode="drive", confirmations=True) if allow_desktop_control else None)
    active_action_task: asyncio.Task[None] | None = None
    active_action_name: str = ""

    async def _send_tool_result(call_id: str, name: str, result: Any, *, is_error: bool = False) -> None:
        sender = getattr(session, "send_tool_result", None)
        if callable(sender):
            await sender(call_id, name, result, is_error=is_error)

    async def _cancel_active_action(reason: str) -> None:
        nonlocal active_action_task, active_action_name
        task = active_action_task
        name = active_action_name
        active_action_task = None
        active_action_name = ""
        desktop_acting_lease.force_release(reason=reason)
        if annotation_state is not None:
            annotation_state.clear()
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            on_event(LiveDuplexEvent("action_interrupted", {"name": name, "reason": reason}))

    def _map_preview_xy(args: Mapping[str, Any]) -> tuple[int, int]:
        nx = max(0.0, min(1.0, float(args.get("norm_x", 0.5))))
        ny = max(0.0, min(1.0, float(args.get("norm_y", 0.5))))
        if display_bounds:
            bx = int(display_bounds.get("x", 0))
            by = int(display_bounds.get("y", 0))
            bw = max(1, int(display_bounds.get("width", 1000)))
            bh = max(1, int(display_bounds.get("height", 1000)))
            return bx + round(nx * bw), by + round(ny * bh)
        return round(nx * 1000), round(ny * 1000)

    async def _execute_tool_call(call_id: str, name: str, args: Mapping[str, Any]) -> None:
        tool = (name or "").strip().lower()
        is_visual = tool in _VISUAL_ONLY_TOOLS
        is_mutating = tool in _MUTATING_DESKTOP_TOOLS

        if is_visual and not allow_annotations:
            result = {"ok": False, "error": "annotations_disabled"}
            on_event(LiveDuplexEvent("action_blocked", {"name": tool, "reason": "annotations_disabled"}))
            await _send_tool_result(call_id, tool, result, is_error=True)
            return

        if not is_visual and not allow_desktop_control:
            result = {"ok": False, "error": "desktop_control_disabled"}
            on_event(LiveDuplexEvent("action_blocked", {"name": tool, "reason": "desktop_control_disabled"}))
            await _send_tool_result(call_id, tool, result, is_error=True)
            return

        if is_mutating and opted_display_ids and display_present is not None:
            missing = [did for did in opted_display_ids if not display_present(did)]
            if missing:
                result = {"ok": False, "error": "pinned_display_disconnected", "missing_displays": missing}
                on_event(
                    LiveDuplexEvent(
                        "display_lost",
                        {
                            "display_id": missing[0],
                            "missing_displays": missing,
                            "message": f"Opted-in display {missing[0]!r} disconnected before action {tool}.",
                        },
                    )
                )
                stop_event.set()
                await _send_tool_result(call_id, tool, result, is_error=True)
                return

        if is_mutating and gate is not None:
            cmd = _tool_call_to_command(tool, args)
            if annotation_state is not None and "norm_x" in args and "norm_y" in args:
                px, py = _map_preview_xy(args)
                annotation_state.show_target_preview(px, py, label=tool)
            verdict = await gate.evaluate(cmd)
            if verdict.decision == "deny":
                if annotation_state is not None:
                    annotation_state.clear()
                result = {"ok": False, "error": verdict.reason, "decision": "deny"}
                on_event(LiveDuplexEvent("action_blocked", {"name": tool, "reason": verdict.reason}))
                await _send_tool_result(call_id, tool, result, is_error=True)
                return
            if verdict.decision == "confirm":
                approved = False
                if confirm_action is not None:
                    approved = bool(await _invoke_maybe_async(confirm_action, tool, args, verdict))
                if not approved:
                    if annotation_state is not None:
                        annotation_state.clear()
                    result = {"ok": False, "error": verdict.reason, "decision": "confirm_denied"}
                    on_event(LiveDuplexEvent("action_blocked", {"name": tool, "reason": verdict.reason}))
                    await _send_tool_result(call_id, tool, result, is_error=True)
                    return

        executor = tool_executor
        if executor is None:
            from distr.core.agent.services.live.gemini_live_desktop import execute_live_desktop_tool

            def _default_exec(t_name: str, t_args: Mapping[str, Any]) -> Any:
                return execute_live_desktop_tool(t_name, dict(t_args))

            executor = _default_exec

        lease_token = None
        if is_mutating:
            try:
                holder = desktop_acting_lease.acquire("live-desktop", task_label=f"live:{tool}")
                lease_token = holder.token
            except ActingLeaseError as exc:
                result = {"ok": False, "error": str(exc)}
                on_event(LiveDuplexEvent("action_blocked", {"name": tool, "reason": "acting_lease_busy"}))
                await _send_tool_result(call_id, tool, result, is_error=True)
                return

        try:
            if is_visual and annotation_state is not None:
                if tool == "clear_annotations":
                    annotation_state.clear()
                elif tool == "annotate_screen":
                    px, py = _map_preview_xy(args)
                    sem_color = str(args.get("color") or "#22d3ee")
                    annotation_state.show_text_reply(
                        px,
                        py,
                        label=str(args.get("text") or args.get("kind") or "label"),
                        norm_x=float(args.get("norm_x", 0.5)),
                        norm_y=float(args.get("norm_y", 0.5)),
                        semantic_color=sem_color,
                    )
            if inspect.iscoroutinefunction(executor):
                outcome = await executor(tool, args)
            else:
                outcome = await asyncio.to_thread(executor, tool, args)
                if inspect.isawaitable(outcome):
                    outcome = await outcome
            on_event(LiveDuplexEvent("action_executed", {"name": tool, "args": dict(args), "result": outcome}))
            await _send_tool_result(call_id, tool, outcome, is_error=not bool((outcome or {}).get("ok", True)))
        except asyncio.CancelledError:
            await _send_tool_result(call_id, tool, {"ok": False, "error": "interrupted"}, is_error=True)
            raise
        finally:
            if lease_token is not None:
                desktop_acting_lease.release(lease_token)

    async def listen():
        nonlocal active_action_task, active_action_name
        async for event in session.events():
            on_event(event)
            if event.kind == "created":
                ready.set()
            elif event.kind == "barge_in":
                await _cancel_active_action("live_barge_in")
            elif event.kind == "tool_call":
                await _cancel_active_action("superseded_by_new_action")
                call_id = str(event.data.get("call_id") or "")
                name = str(event.data.get("name") or "")
                args = event.data.get("arguments") if isinstance(event.data.get("arguments"), Mapping) else {}
                active_action_name = name
                active_action_task = asyncio.create_task(_execute_tool_call(call_id, name, args))
            if event.kind in {"stop_command", "error", "reconnect", "closed"}:
                await _cancel_active_action(f"live_{event.kind}")
                stop_event.set()
                return

    async def watch_interrupt():
        while not stop_event.is_set():
            await interrupt_event.wait()
            interrupt_event.clear()
            await _cancel_active_action("user_interrupt")

    async def watch_stop():
        await stop_signal.wait()
        await _cancel_active_action("user_stop")
        stop_event.set()

    async def _forward_audio_stream(stream: AsyncIterable[bytes]) -> None:
        await asyncio.wait_for(ready.wait(), timeout=15)
        async for chunk in stream:
            if stop_event.is_set():
                return
            if len(chunk) % 2:
                raise ValueError("Incomplete PCM16 sample")
            await session.send_audio_pcm(chunk)

    def sample():
        if opted_display_ids and display_present is not None:
            missing = [did for did in opted_display_ids if not display_present(did)]
            if missing:
                raise DisplayUnavailableError(f"Opted-in display {missing[0]!r} disconnected.")
        result = capture()
        if not isinstance(result, Mapping):
            return None
        if result.get("display_missing"):
            raise DisplayUnavailableError(f"Opted-in display {result.get('display_id') or opted_display_ids!r} disconnected.")
        if len(opted_display_ids) == 1:
            returned_id = result.get("display_id")
            if returned_id is not None and str(returned_id) != opted_display_ids[0]:
                raise DisplayUnavailableError(
                    f"Captured display {returned_id!r} does not match pinned display {opted_display_ids[0]!r}."
                )
        elif opted_display_ids:
            returned_ids = result.get("display_ids")
            if returned_ids is not None:
                ret_set = {str(x) for x in returned_ids}
                if ret_set != set(opted_display_ids):
                    raise DisplayUnavailableError(
                        f"Captured displays {sorted(ret_set)} do not match opted-in displays {sorted(opted_display_ids)}."
                    )
        if result.get("secure_rects") is None:
            return None
        return frames.prepare(result)

    async def send_frames():
        await ready.wait()
        while not stop_event.is_set():
            try:
                image = await asyncio.to_thread(sample)
            except DisplayUnavailableError as exc:
                await _cancel_active_action("display_lost")
                on_event(
                    LiveDuplexEvent(
                        "display_lost",
                        {"display_id": pinned_display_id, "message": str(exc)},
                    )
                )
                stop_event.set()
                return
            if image is not None:
                if annotation_state is not None:
                    annotation_state.update_backdrop_frame(image, display_bounds=display_bounds)
                await session.send_video_frame(image)
            await asyncio.sleep(interval)

    tasks = []
    try:
        await session.connect()
        listen_task = asyncio.create_task(listen())
        tasks = [listen_task]
        if audio is not None:
            tasks.append(asyncio.create_task(_forward_audio_stream(audio)))
        if system_audio is not None:
            tasks.append(asyncio.create_task(_forward_audio_stream(system_audio)))
        if capture is not None:
            tasks.append(asyncio.create_task(send_frames()))
        if interrupt_event is not None:
            tasks.append(asyncio.create_task(watch_interrupt()))
        if stop_signal is not None:
            tasks.append(asyncio.create_task(watch_stop()))
        # Keep listening until listen ends or stop_event triggers.
        pending = set(tasks)
        while listen_task in pending and not stop_event.is_set():
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
    finally:
        await _cancel_active_action("session_closed")
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await session.close()
