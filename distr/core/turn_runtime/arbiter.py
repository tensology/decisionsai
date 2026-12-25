"""Turn Arbiter: serialised speech delivery with capture cueing and barge-in.

The arbiter sits at the boundary between response production and speech output.
It owns:
- one-speaker-at-a-time delivery across surfaces;
- dictation/PTT capture locking (no speech starts during capture);
- parking an interrupted/ready response while the user dictates and resuming
  it once capture + processing finish and the quiet gap passes;
- grouping subagent/chunk completions under one parent turn;
- capture/barge-in telemetry.

It is deliberately transport-agnostic: callers provide a ``deliver`` callback
(desktop TTS command, remote/Telegram delivery, etc.) and an optional
``interrupt`` callback.
"""
from __future__ import annotations

import re
import threading
import time
from typing import Any, Callable

_CAPTURE_EVENTS = {
    "stt_capture_started": ("capture", True),
    "stt_capture_stopped": ("capture", False),
    "dictation_started": ("dictation", True),
    "dictation_stopped": ("dictation", False),
    "dictation_processing_started": ("dictation_processing", True),
    "dictation_processing_finished": ("dictation_processing", False),
}

_STEER_HINTS = re.compile(
    r"(?i)^\s*(?:actually|instead|wait|hold on|use|don'?t|do not|change|target|keep|also|"
    r"make it|add|remove|move|rename|switch|focus on)\b"
)
_STOP_RE = re.compile(r"(?i)^\s*(?:stop|cancel|abort|never\s*mind|nevermind|forget it|hold off)\b")


def _clean(value: Any, limit: int = 12000) -> str:
    return str(value or "").strip()[:limit]


class TurnArbiter:
    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        quiet_gap: float = 2.5,
        response_gap: float = 0.2,
        expires: float = 600.0,
        schedule: Callable[[float, Callable[[], None]], Any] | None = None,
        deliver: Callable[[dict[str, Any]], Any] | None = None,
        interrupt: Callable[[str], Any] | None = None,
        telemetry: Callable[..., None] | None = None,
    ) -> None:
        self.clock = clock
        self.quiet_gap = float(quiet_gap)
        self.response_gap = float(response_gap)
        self.expires = float(expires)
        self.schedule = schedule or self._default_schedule
        self.deliver = deliver
        self.interrupt = interrupt
        self._telemetry = telemetry
        self.lock = threading.RLock()
        self.turns: dict[str, dict[str, Any]] = {}
        self.utterances: dict[str, dict[str, Any]] = {}
        self._utterance_order: list[str] = []
        self._capture: set[str] = set()
        self.last_signal = float("-inf")
        self._active_utterance_id: str | None = None
        self._audio_busy = False
        self._timer: Any = None
        self._sequence = 0
        self._turn_counter = 0
        self._utterance_counter = 0

    @staticmethod
    def _default_schedule(delay: float, callback: Callable[[], None]) -> Any:
        timer = threading.Timer(delay, callback)
        timer.daemon = True
        timer.start()
        return timer

    # ------------------------------------------------------------------
    # Telemetry
    # ------------------------------------------------------------------
    def _emit(self, event: str, **fields: Any) -> None:
        try:
            if self._telemetry is not None:
                self._telemetry(event, **fields)
                return
            from distr.core.workflow.queue_metrics import record_event

            record_event(event, **fields)
        except Exception:
            pass

    def _turn_fields(self, turn: dict[str, Any] | None) -> dict[str, Any]:
        if not turn:
            return {}
        return {
            "turn_id": turn.get("id"),
            "parent_turn_id": turn.get("parent_turn_id"),
            "surface": turn.get("surface"),
            "kind": turn.get("kind"),
            "altitude": turn.get("altitude"),
            "depth": turn.get("depth"),
            "response_policy": turn.get("response_policy"),
            "chat_id": turn.get("chat_id"),
            "thread_id": turn.get("thread_id"),
        }

    # ------------------------------------------------------------------
    # Turns and utterances
    # ------------------------------------------------------------------
    def register_turn(
        self,
        *,
        turn_id: str | None = None,
        parent_turn_id: str | None = None,
        surface: str = "desktop",
        chat_id: int | None = None,
        thread_id: int | None = None,
        kind: str = "question",
        altitude: str = "outcome",
        depth: str = "surface",
        response_policy: str = "answer_now",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            self._turn_counter += 1
            generated = turn_id or f"turn-{self._turn_counter}"
            if generated in self.turns:
                return self.turns[generated]
            self._sequence += 1
            turn = {
                "id": generated,
                "parent_turn_id": parent_turn_id,
                "surface": str(surface or "desktop"),
                "chat_id": chat_id,
                "thread_id": thread_id,
                "kind": str(kind or "question"),
                "altitude": str(altitude or "outcome"),
                "depth": str(depth or "surface"),
                "response_policy": str(response_policy or "answer_now"),
                "state": "received",
                "sequence": self._sequence,
                "created_at": self.clock(),
                "ready_at": None,
                "cued_at": None,
                "speech_started_at": None,
                "interrupted_at": None,
                "completed_at": None,
                "parts": [],
                "metadata": dict(metadata or {}),
            }
            self.turns[generated] = turn
            self._emit("turn_received", **self._turn_fields(turn))
            return turn

    def append_response_part(self, turn_id: str, text: str, *, part: str = "final") -> None:
        clean = _clean(text)
        if not clean:
            return
        with self.lock:
            turn = self.turns.get(str(turn_id))
            if not turn:
                turn = self.register_turn(turn_id=str(turn_id))
            turn["parts"].append({"part": part, "text": clean})
            if turn.get("state") in {"received", "thinking"}:
                turn["state"] = "awaiting_subagents"

    def set_ack(self, turn_id: str, text: str, *, deliver: Callable[[dict[str, Any]], Any] | None = None) -> str | None:
        clean = _clean(text)
        if not clean:
            return None
        with self.lock:
            turn = self.turns.get(str(turn_id))
            if not turn:
                return None
            turn["state"] = "thinking"
            return self._enqueue_utterance(turn, clean, kind="ack", deliver=deliver)

    def set_response(
        self,
        turn_id: str,
        text: str | None = None,
        *,
        deliver: Callable[[dict[str, Any]], Any] | None = None,
        final: bool = True,
    ) -> str | None:
        clean = _clean(text)
        with self.lock:
            turn = self.turns.get(str(turn_id))
            if not turn:
                turn = self.register_turn(turn_id=str(turn_id))
            if clean:
                # Avoid duplicating the exact same part.
                if not any(part.get("text") == clean and part.get("part") == "final" for part in turn["parts"]):
                    turn["parts"].append({"part": "final", "text": clean})
            if final:
                turn["ready_at"] = turn.get("ready_at") or self.clock()
                turn["state"] = "ready"
                combined = clean or "\n".join(
                    str(part.get("text") or "") for part in turn["parts"] if part.get("part") == "final"
                )
                if combined:
                    return self._enqueue_utterance(turn, combined, kind="final", deliver=deliver)
                return None
            return None

    def finish_response(self, turn_id: str, *, deliver: Callable[[dict[str, Any]], Any] | None = None) -> str | None:
        return self.set_response(str(turn_id), None, deliver=deliver, final=True)

    def submit_speech(
        self,
        text: str,
        *,
        source: str = "user_requested",
        turn_id: str | None = None,
        parent_turn_id: str | None = None,
        surface: str = "desktop",
        chat_id: int | None = None,
        thread_id: int | None = None,
        kind: str = "answer",
        altitude: str = "outcome",
        depth: str = "surface",
        response_policy: str = "answer_now",
        deliver: Callable[[dict[str, Any]], Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str | None:
        clean = _clean(text)
        if not clean:
            return None
        with self.lock:
            if turn_id and str(turn_id) in self.turns:
                turn = self.turns[str(turn_id)]
                if metadata:
                    turn.setdefault("metadata", {}).update(metadata)
            else:
                turn = self.register_turn(
                    turn_id=turn_id,
                    parent_turn_id=parent_turn_id,
                    surface=surface,
                    chat_id=chat_id,
                    thread_id=thread_id,
                    kind=kind,
                    altitude=altitude,
                    depth=depth,
                    response_policy=response_policy,
                    metadata={"source": source, **(metadata or {})},
                )
            turn["ready_at"] = turn.get("ready_at") or self.clock()
            turn["state"] = "ready"
            if not any(part.get("text") == clean for part in turn["parts"]):
                turn["parts"].append({"part": "final", "text": clean})
            utterance_id = self._enqueue_utterance(turn, clean, kind="final", deliver=deliver, source=source)
            self._maybe_flush()
            return utterance_id

    def _enqueue_utterance(
        self,
        turn: dict[str, Any],
        text: str,
        *,
        kind: str,
        deliver: Callable[[dict[str, Any]], Any] | None = None,
        source: str = "user_requested",
    ) -> str:
        self._utterance_counter += 1
        utterance_id = f"utt-{self._utterance_counter}"
        utterance = {
            "id": utterance_id,
            "turn_id": turn["id"],
            "text": text,
            "kind": kind,
            "source": source,
            "state": "queued",
            "sequence": self._sequence + 1,
            "created_at": self.clock(),
            "started_at": None,
            "cued_at": None,
            "deliver": deliver,
            "cued_emitted": False,
            "interrupted_emitted": False,
        }
        self._sequence += 1
        self.utterances[utterance_id] = utterance
        self._utterance_order.append(utterance_id)
        return utterance_id

    # ------------------------------------------------------------------
    # Capture / barge-in
    # ------------------------------------------------------------------
    def on_capture(self, kind: str, active: bool) -> None:
        key = str(kind or "capture")
        with self.lock:
            self.last_signal = self.clock()
            if active:
                self._capture.add(key)
                self._park_active_for_capture()
                return
            self._capture.discard(key)
            if not self._capture:
                self._wake(self.quiet_gap)
                self._maybe_flush()

    def on_speech_event(self, event: str, data: dict[str, Any] | None = None) -> None:
        """Feed existing desktop event names into the arbiter."""
        data = data or {}
        if event in _CAPTURE_EVENTS:
            kind, active = _CAPTURE_EVENTS[event]
            self.on_capture(kind, active)
        elif event == "remote_turn_signal":
            kind = str(data.get("kind") or "remote")
            self.on_capture(f"remote:{kind}", bool(data.get("active")))
        elif event == "tts_started":
            with self.lock:
                self._audio_busy = True
                if self._active_utterance_id:
                    utterance = self.utterances.get(self._active_utterance_id)
                    if utterance and utterance.get("state") == "queued":
                        utterance["state"] = "speaking"
        elif event in {"playback_finished", "tts_stopped", "tts_error", "read_aloud_finished"}:
            self.on_speech_finished()

    def _park_active_for_capture(self) -> None:
        utterance = self.utterances.get(self._active_utterance_id) if self._active_utterance_id else None
        if not utterance or utterance.get("state") != "speaking":
            return
        utterance["state"] = "held"
        utterance["cued_at"] = self.clock()
        turn = self.turns.get(utterance["turn_id"])
        if turn:
            turn["state"] = "held"
            turn["interrupted_at"] = self.clock()
        self._active_utterance_id = None
        self._audio_busy = False
        if not utterance.get("interrupted_emitted"):
            utterance["interrupted_emitted"] = True
            self._emit(
                "turn_speech_interrupted",
                **self._turn_fields(turn),
                utterance_id=utterance["id"],
                reason="capture",
            )
        try:
            if self.interrupt is not None:
                self.interrupt(utterance["turn_id"])
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Speech lifecycle / delivery
    # ------------------------------------------------------------------
    def on_speech_started(self, turn_id: str | None = None) -> None:
        with self.lock:
            self._audio_busy = True
            if self._active_utterance_id and not turn_id:
                return
            target_id = None
            if turn_id:
                for uid, utter in self.utterances.items():
                    if utter.get("turn_id") == str(turn_id) and utter.get("state") == "speaking":
                        target_id = uid
                        break
            else:
                for uid in self._utterance_order:
                    if self.utterances[uid].get("state") == "speaking":
                        target_id = uid
                        break
            if target_id:
                self._mark_started(target_id)

    def on_speech_finished(self, turn_id: str | None = None) -> None:
        with self.lock:
            self._audio_busy = False
            active_id = self._active_utterance_id
            if active_id is None and turn_id:
                for uid, utter in self.utterances.items():
                    if utter.get("turn_id") == str(turn_id) and utter.get("state") == "speaking":
                        active_id = uid
                        break
            if active_id:
                self._finish_utterance(active_id)
            if not self._capture:
                self._wake(self.response_gap)
                self._maybe_flush()

    def _mark_started(self, utterance_id: str) -> None:
        utterance = self.utterances.get(utterance_id)
        if not utterance:
            return
        utterance["state"] = "speaking"
        utterance["started_at"] = utterance.get("started_at") or self.clock()
        self._active_utterance_id = utterance_id
        turn = self.turns.get(utterance["turn_id"])
        if turn:
            turn["state"] = "speaking"
            turn["speech_started_at"] = turn.get("speech_started_at") or self.clock()
            self._emit(
                "turn_speech_started",
                **self._turn_fields(turn),
                utterance_id=utterance_id,
                seconds=round(max(0.0, self.clock() - float(turn.get("created_at") or self.clock())), 3),
            )

    def _finish_utterance(self, utterance_id: str) -> None:
        utterance = self.utterances.get(utterance_id)
        if not utterance:
            return
        if utterance.get("state") == "done":
            return
        utterance["state"] = "done"
        if self._active_utterance_id == utterance_id:
            self._active_utterance_id = None
        turn = self.turns.get(utterance["turn_id"])
        if turn and not any(
            self.utterances[uid].get("turn_id") == turn["id"]
            and self.utterances[uid].get("state") not in {"done", "cancelled"}
            for uid in self._utterance_order
        ):
            turn["state"] = "done"
            turn["completed_at"] = self.clock()
            self._emit(
                "turn_completed",
                **self._turn_fields(turn),
                seconds=round(max(0.0, self.clock() - float(turn.get("created_at") or self.clock())), 3),
            )

    def _next_ready(self) -> dict[str, Any] | None:
        now = self.clock()
        candidates = []
        for uid in self._utterance_order:
            utter = self.utterances[uid]
            if utter.get("state") not in {"queued", "held"}:
                continue
            if now - float(utter.get("created_at") or 0) > self.expires:
                utter["state"] = "done"
                turn = self.turns.get(utter["turn_id"])
                self._emit("response_lost", **self._turn_fields(turn), utterance_id=uid, reason="expired")
                continue
            candidates.append(utter)
        if not candidates:
            return None
        candidates.sort(key=lambda item: (float(item.get("sequence") or 0), float(item.get("created_at") or 0)))
        return candidates[0]

    def _cued_if_blocked(self, utterance: dict[str, Any]) -> None:
        if utterance.get("cued_emitted"):
            return
        turn = self.turns.get(utterance["turn_id"])
        reason = "capture" if self._capture else ("speaking" if self._active_utterance_id or self._audio_busy else "")
        if not reason:
            return
        utterance["cued_emitted"] = True
        utterance["cued_at"] = self.clock()
        if turn:
            turn["cued_at"] = turn.get("cued_at") or self.clock()
            if turn.get("state") == "ready":
                turn["state"] = "cued"
        self._emit("turn_speech_cued", **self._turn_fields(turn), utterance_id=utterance["id"], reason=reason)

    def _pick_and_play(self) -> bool:
        if self._capture or self._audio_busy or self._active_utterance_id is not None:
            return False
        if self.clock() - self.last_signal < self.quiet_gap:
            return False
        utterance = self._next_ready()
        if not utterance:
            return False
        self._mark_started(utterance["id"])
        turn = self.turns.get(utterance["turn_id"])
        payload = {
            "turn_id": utterance["turn_id"],
            "utterance_id": utterance["id"],
            "text": utterance["text"],
            "kind": utterance["kind"],
            "source": utterance.get("source") or "user_requested",
            "surface": (turn or {}).get("surface"),
            "chat_id": (turn or {}).get("chat_id"),
            "thread_id": (turn or {}).get("thread_id"),
            "altitude": (turn or {}).get("altitude"),
            "depth": (turn or {}).get("depth"),
            "response_policy": (turn or {}).get("response_policy"),
            "metadata": dict((turn or {}).get("metadata") or {}),
        }
        callback = utterance.get("deliver") or self.deliver
        if callback is None:
            return True
        try:
            callback(payload)
        except Exception:
            utterance["state"] = "failed"
            self._active_utterance_id = None
            self._emit("response_lost", **self._turn_fields(turn), utterance_id=utterance["id"], reason="delivery_error")
            self._wake(self.response_gap)
            return False
        return True

    def _maybe_flush(self) -> bool:
        with self.lock:
            if self._capture or self._audio_busy or self._active_utterance_id is not None:
                utterance = self._next_ready()
                if utterance:
                    self._cued_if_blocked(utterance)
                return False
            remaining = self.quiet_gap - (self.clock() - self.last_signal)
            if remaining > 0:
                utterance = self._next_ready()
                if utterance:
                    self._cued_if_blocked(utterance)
                self._wake(min(remaining, 0.25))
                return False
            return self._pick_and_play()

    def flush(self) -> bool:
        """Attempt delivery now (honours capture/quiet gap)."""
        with self.lock:
            return self._maybe_flush()

    def _wake(self, delay: float) -> None:
        if self._timer is not None:
            return

        def later() -> None:
            with self.lock:
                self._timer = None
            self.flush()

        self._timer = self.schedule(max(0.01, float(delay)), later)

    # ------------------------------------------------------------------
    # Cancellation / steering
    # ------------------------------------------------------------------
    def cancel_turn(self, turn_id: str, *, reason: str = "stopped") -> None:
        with self.lock:
            turn = self.turns.get(str(turn_id))
            if not turn:
                return
            turn["state"] = "cancelled"
            cancelled_active = False
            for uid in self._utterance_order:
                utter = self.utterances[uid]
                if utter.get("turn_id") != turn["id"]:
                    continue
                if utter.get("state") in {"done", "cancelled"}:
                    continue
                if utter.get("state") == "speaking" or uid == self._active_utterance_id:
                    cancelled_active = True
                    self._active_utterance_id = None
                    self._audio_busy = False
                utter["state"] = "cancelled"
            if cancelled_active or turn.get("state") == "cancelled":
                self._emit("turn_superseded", **self._turn_fields(turn), reason=reason)
            try:
                if cancelled_active and self.interrupt is not None:
                    self.interrupt(turn["id"])
            except Exception:
                pass
            if not self._capture:
                self._wake(self.response_gap)
                self._maybe_flush()

    def classify_followup(self, text: str, *, active_work_turn_id: str | None = None) -> str:
        """Decide how a request arriving during active work is handled.

        Returns ``cancel``, ``steer``, ``queue`` or ``new_turn``.
        """
        clean = str(text or "").strip()
        if not clean:
            return "queue" if active_work_turn_id else "new_turn"
        if active_work_turn_id and _STOP_RE.match(clean):
            return "cancel"
        if active_work_turn_id and _STEER_HINTS.match(clean):
            return "steer"
        try:
            from distr.core.workflow.actionability import classify_actionability

            decision = classify_actionability(clean, surface="voice")
            if active_work_turn_id and decision.get("kind") == "remark":
                return "steer"
            if active_work_turn_id and decision.get("kind") in {"question", "status"}:
                return "queue"
        except Exception:
            pass
        return "queue" if active_work_turn_id else "new_turn"

    def queue_depth(self) -> dict[str, Any]:
        with self.lock:
            pending = [u for u in self.utterances.values() if u.get("state") in {"queued", "held", "speaking"}]
            return {
                "pending": len(pending),
                "capture": sorted(self._capture),
                "speaking": self._active_utterance_id,
                "quiet_gap_remaining": max(0.0, self.quiet_gap - (self.clock() - self.last_signal)),
            }

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "turns": {tid: dict(turn) for tid, turn in self.turns.items()},
                "utterances": {uid: {k: v for k, v in utter.items() if k != "deliver"} for uid, utter in self.utterances.items()},
                "capture": sorted(self._capture),
                "speaking": self._active_utterance_id,
                "queue_depth": self.queue_depth(),
            }


def turn_arbiter_enabled() -> bool:
    import os

    env = os.environ.get("DECISIONS_TURN_ARBITER", "").strip().lower()
    if env in {"1", "true", "yes", "on"}:
        return True
    if env in {"0", "false", "no", "off"}:
        return False
    try:
        from distr.core.settings import load_settings_from_db

        return bool((load_settings_from_db() or {}).get("turn_arbiter_enabled", True))
    except Exception:
        return True


def arbiter_for(app: Any) -> TurnArbiter:
    arbiter = getattr(app, "_turn_arbiter", None)
    if isinstance(arbiter, TurnArbiter):
        return arbiter

    def deliver(payload: dict[str, Any]) -> None:
        sender = getattr(app, "_send_command_to_agent", None)
        if callable(sender):
            data = {
                "text": payload.get("text", ""),
                "speech_source": payload.get("source") or "user_requested",
                "turn_id": payload.get("turn_id"),
                "_turn_gate_released": True,
                "_arbiter_delivered": True,
            }
            sender("speak_text_directly", data)

    def interrupt(_turn_id: str) -> None:
        sender = getattr(app, "_send_command_to_agent", None)
        if callable(sender):
            sender("interrupt_tts", {})

    arbiter = TurnArbiter(deliver=deliver, interrupt=interrupt)
    app._turn_arbiter = arbiter
    return arbiter


def submit_speech(
    app: Any,
    data: dict[str, Any],
    *,
    deliver: Callable[[dict[str, Any]], Any] | None = None,
) -> str | None:
    """Route one speech payload through the app's TurnArbiter."""
    text = str(data.get("text") or "")
    if not text.strip():
        return None
    source = str(data.get("speech_source") or "user_requested")
    if not turn_arbiter_enabled():
        payload = {
            "text": text,
            "source": source,
            "speech_source": source,
            "kind": "background" if source.startswith("background:") else "answer",
            "surface": str(data.get("surface") or "desktop"),
            "chat_id": data.get("chat_id"),
            "thread_id": data.get("thread_id"),
            "turn_id": data.get("turn_id"),
        }
        try:
            if deliver is not None:
                deliver(payload)
            elif callable(getattr(app, "_send_command_to_agent", None)):
                app._send_command_to_agent("speak_text_directly", {**data, "text": text})
        except Exception:
            pass
        return None
    arbiter = arbiter_for(app)
    metadata = {
        key: data.get(key)
        for key in ("_turn_gate_released", "_speech_held_at", "_turn_gate_signal_at", "provider", "playback_id")
        if key in data
    }
    return arbiter.submit_speech(
        text,
        source=source,
        turn_id=str(data.get("turn_id")) if data.get("turn_id") else None,
        parent_turn_id=str(data.get("parent_turn_id")) if data.get("parent_turn_id") else None,
        surface=str(data.get("surface") or "desktop"),
        chat_id=data.get("chat_id"),
        thread_id=data.get("thread_id"),
        kind=str(data.get("kind") or ("background" if source.startswith("background:") else "answer")),
        altitude=str(data.get("altitude") or "outcome"),
        depth=str(data.get("depth") or "surface"),
        response_policy=str(data.get("response_policy") or "answer_now"),
        deliver=deliver,
        metadata=metadata,
    )
