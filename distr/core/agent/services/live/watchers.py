"""Zero-token event-driven watchers for Basejump Flight Plans.

Watchers run lightweight local observation (file tailing, AX mutations, idle
timers) at 0 tokens/sec while idle and emit compact ``WatchEvent`` deltas only
when a watched app or coding thread actually changes state.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Mapping, Optional, Sequence

from distr.core.agent.services.live.scene_graph import AXObserverInvalidator, LiveSceneGraph


@dataclass(frozen=True)
class WatchEvent:
    kind: str  # transcript_delta | ax_mutation | idle_timeout | window_change
    source_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)


EventCallback = Callable[[WatchEvent], None]

_APPROVAL_RE = re.compile(
    r"\b(approve|approval|confirm|permission|allow\s+once|proceed\?|waiting\s+for\s+user|requires?\s+approval)\b",
    re.IGNORECASE,
)
_ERROR_RE = re.compile(
    r"\b(traceback|error:|failed|exception|exit\s+code\s+[1-9]|assertionerror)\b",
    re.IGNORECASE,
)
_DONE_RE = re.compile(
    r"\b(100%\s+done|task\s+complete|completed\s+successfully|all\s+tests\s+passed|finished)\b",
    re.IGNORECASE,
)


def classify_transcript_line(line: str) -> str:
    """Heuristically classify a newly appended transcript/log line with 0 LLM tokens."""
    text = (line or "").strip()
    if not text:
        return "empty"
    # Try compact JSONL parsing first (Antigravity / Codex / Claude transcripts)
    snippet = text
    if text.startswith("{") and text.endswith("}"):
        try:
            obj = json.loads(text)
            if isinstance(obj, Mapping):
                ev_type = str(obj.get("type") or obj.get("event") or obj.get("status") or "").lower()
                if any(k in ev_type for k in ("approval", "permission", "confirm", "blocked")):
                    return "approval_needed"
                if any(k in ev_type for k in ("error", "fail", "exception")):
                    return "error"
                if any(k in ev_type for k in ("done", "complete", "finished", "turn_end")):
                    return "turn_complete"
                snippet = str(obj.get("text") or obj.get("message") or obj.get("content") or text)
        except Exception:
            pass
    if _APPROVAL_RE.search(snippet):
        return "approval_needed"
    if _ERROR_RE.search(snippet):
        return "error"
    if _DONE_RE.search(snippet):
        return "turn_complete"
    return "activity"


class BaseWatcher:
    """Base lifecycle contract for Flight Plan watchers."""

    def __init__(self, source_id: str) -> None:
        self.source_id = str(source_id or "watcher")
        self._stop_event = threading.Event()
        self._running = False

    @property
    def is_running(self) -> bool:
        return self._running and not self._stop_event.is_set()

    def start(self, on_event: EventCallback) -> None:
        raise NotImplementedError

    def stop(self) -> None:
        self._stop_event.set()
        self._running = False


class TranscriptTailWatcher(BaseWatcher):
    """Watches one or more local JSONL/log transcript files for new lines (<50ms latency, 0 tokens)."""

    def __init__(
        self,
        source_id: str,
        paths: Sequence[str | Path],
        *,
        poll_interval_s: float = 0.25,
        from_end: bool = True,
    ) -> None:
        super().__init__(source_id)
        self.paths = [Path(p).expanduser() for p in paths if str(p).strip()]
        self.poll_interval_s = max(0.05, float(poll_interval_s))
        self.from_end = bool(from_end)
        self._offsets: dict[Path, int] = {}
        self._inodes: dict[Path, int] = {}
        self._thread: Optional[threading.Thread] = None
        self._callback: Optional[EventCallback] = None
        self._init_offsets()

    def _init_offsets(self) -> None:
        for p in self.paths:
            try:
                st = p.stat()
                self._inodes[p] = int(st.st_ino)
                self._offsets[p] = int(st.st_size) if self.from_end else 0
            except OSError:
                self._offsets[p] = 0

    def poll_once(self) -> list[WatchEvent]:
        """Synchronously check watched files for appended lines and emit events."""
        emitted: list[WatchEvent] = []
        for p in self.paths:
            try:
                st = p.stat()
            except OSError:
                continue
            ino = int(st.st_ino)
            size = int(st.st_size)
            prev_ino = self._inodes.get(p)
            prev_off = self._offsets.get(p, 0)
            if prev_ino is not None and (prev_ino != ino or size < prev_off):
                # File rotated or truncated
                prev_off = 0
            self._inodes[p] = ino
            if size <= prev_off:
                continue
            try:
                with p.open("rb") as fh:
                    fh.seek(prev_off)
                    chunk = fh.read(size - prev_off)
                    self._offsets[p] = fh.tell()
            except OSError:
                continue
            text = chunk.decode("utf-8", errors="replace")
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                signal = classify_transcript_line(line)
                ev = WatchEvent(
                    kind="transcript_delta",
                    source_id=self.source_id,
                    payload={
                        "path": str(p),
                        "signal": signal,
                        "line": line[:600],
                    },
                )
                emitted.append(ev)
                if self._callback is not None and not self._stop_event.is_set():
                    try:
                        self._callback(ev)
                    except Exception:
                        pass
        return emitted

    def start(self, on_event: EventCallback) -> None:
        if self._running:
            return
        self._stop_event.clear()
        self._callback = on_event
        self._running = True

        def _loop() -> None:
            try:
                while not self._stop_event.is_set():
                    self.poll_once()
                    self._stop_event.wait(timeout=self.poll_interval_s)
            finally:
                self._running = False

        self._thread = threading.Thread(
            target=_loop,
            name=f"flight-tail-{self.source_id[:20]}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        super().stop()
        t = self._thread
        self._thread = None
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.0)


class IdleWatcher(BaseWatcher):
    """Emits an ``idle_timeout`` event once no activity is recorded for ``idle_seconds``."""

    def __init__(
        self,
        source_id: str,
        *,
        idle_seconds: float = 30.0,
        poll_interval_s: float = 0.25,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(source_id)
        self.idle_seconds = max(0.05, float(idle_seconds))
        self.poll_interval_s = max(0.02, float(poll_interval_s))
        self._clock = clock
        self._last_activity = float(clock())
        self._fired_for_window = False
        self._lock = threading.Lock()
        self._callback: Optional[EventCallback] = None
        self._thread: Optional[threading.Thread] = None

    def note_activity(self) -> None:
        with self._lock:
            self._last_activity = float(self._clock())
            self._fired_for_window = False

    def poll_once(self) -> Optional[WatchEvent]:
        with self._lock:
            elapsed = float(self._clock()) - self._last_activity
            if self._fired_for_window or elapsed < self.idle_seconds:
                return None
            self._fired_for_window = True
        ev = WatchEvent(
            kind="idle_timeout",
            source_id=self.source_id,
            payload={"idle_seconds": round(elapsed, 2)},
        )
        if self._callback is not None and not self._stop_event.is_set():
            try:
                self._callback(ev)
            except Exception:
                pass
        return ev

    def start(self, on_event: EventCallback) -> None:
        if self._running:
            return
        self._stop_event.clear()
        self._callback = on_event
        self.note_activity()
        self._running = True

        def _loop() -> None:
            try:
                while not self._stop_event.is_set():
                    self.poll_once()
                    self._stop_event.wait(timeout=self.poll_interval_s)
            finally:
                self._running = False

        self._thread = threading.Thread(
            target=_loop,
            name=f"flight-idle-{self.source_id[:20]}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        super().stop()
        t = self._thread
        self._thread = None
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.0)


class AXWindowWatcher(BaseWatcher):
    """Wraps ``LiveSceneGraph`` + ``AXObserverInvalidator`` to emit ``ax_mutation`` events."""

    def __init__(
        self,
        source_id: str,
        *,
        scene_graph: LiveSceneGraph,
        pid: Optional[int] = None,
        poll_interval_s: float = 0.25,
    ) -> None:
        super().__init__(source_id)
        self._scene_graph = scene_graph
        self._pid = pid
        self.poll_interval_s = max(0.05, float(poll_interval_s))
        self._last_revision = scene_graph.revision
        self._observer: Optional[AXObserverInvalidator] = None
        self._callback: Optional[EventCallback] = None
        self._thread: Optional[threading.Thread] = None

    def start(self, on_event: EventCallback) -> None:
        if self._running:
            return
        self._stop_event.clear()
        self._callback = on_event
        self._last_revision = self._scene_graph.revision
        self._running = True
        if self._pid is not None:
            try:
                obs = AXObserverInvalidator(self._scene_graph)
                obs.attach(int(self._pid))
                self._observer = obs
            except Exception:
                self._observer = None

        def _loop() -> None:
            try:
                while not self._stop_event.is_set():
                    self._scene_graph.wait_for_mutation(timeout_s=self.poll_interval_s)
                    if self._stop_event.is_set():
                        break
                    rev = self._scene_graph.revision
                    if rev != self._last_revision:
                        self._last_revision = rev
                        self._scene_graph.clear_mutation_signal()
                        ev = WatchEvent(
                            kind="ax_mutation",
                            source_id=self.source_id,
                            payload={"scene_revision": rev, "pid": self._pid},
                        )
                        if self._callback is not None:
                            try:
                                self._callback(ev)
                            except Exception:
                                pass
            finally:
                self._running = False

        self._thread = threading.Thread(
            target=_loop,
            name=f"flight-ax-{self.source_id[:20]}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        super().stop()
        obs = self._observer
        self._observer = None
        if obs is not None:
            try:
                obs.stop()
            except Exception:
                pass
        t = self._thread
        self._thread = None
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.0)


__all__ = [
    "AXWindowWatcher",
    "BaseWatcher",
    "EventCallback",
    "IdleWatcher",
    "TranscriptTailWatcher",
    "WatchEvent",
    "classify_transcript_line",
]
