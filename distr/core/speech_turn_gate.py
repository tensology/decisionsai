"""One background speech gate at the desktop event-loop boundary."""
import re
import threading
import time
from difflib import SequenceMatcher


class SpeechTurnGate:
    def __init__(self, *, clock=time.monotonic, quiet_gap=2.5, expires=600, busy=lambda: False, schedule=None):
        self.clock, self.quiet_gap, self.expires = clock, quiet_gap, expires
        self.busy, self.schedule = busy, schedule or self._schedule
        self.active = set()
        self.last_signal = float("-inf")
        self.held = []
        self.timer = None
        self.lock = threading.RLock()

    @staticmethod
    def _schedule(delay, callback):
        timer = threading.Timer(delay, callback)
        timer.daemon = True
        timer.start()
        return timer

    def signal(self, key, active=None):
        with self.lock:
            self.last_signal = self.clock()
            if active is True:
                self.active.add(key)
            elif active is False:
                self.active.discard(key)

    def submit(self, text, deliver, *, source="user_requested", held_at=None):
        if not source.startswith("background:"):
            deliver()
            return True
        normalized = re.sub(r"\W+", " ", str(text).lower()).strip()
        with self.lock:
            self.held[:] = [item for item in self.held if self.clock() - item[0] < self.expires]
            if not any(SequenceMatcher(None, normalized, item[1]).ratio() >= .9 for item in self.held):
                self.held.append((self.clock() if held_at is None else held_at, normalized, deliver))
            self.flush()
        return True

    def flush(self):
        with self.lock:
            self.held[:] = [item for item in self.held if self.clock() - item[0] < self.expires]
            if not self.held:
                return
            busy = bool(self.active) or self.busy()
            if busy:
                self.last_signal = self.clock()
            remaining = self.quiet_gap - (self.clock() - self.last_signal)
            if busy or remaining > 0:
                self._wake(.25 if busy else remaining)
                return
            _, _, deliver = self.held.pop(0)
            self.last_signal = self.clock()
            deliver()
            if self.held:
                self._wake(self.quiet_gap)

    def _wake(self, delay):
        if self.timer is None:
            def later():
                with self.lock:
                    self.timer = None
                self.flush()
            self.timer = self.schedule(delay, later)


def gate_for(app):
    gate = getattr(app, "_speech_turn_gate", None)
    if not isinstance(gate, SpeechTurnGate):
        def busy():
            manager = getattr(app, "telegram_manager", None)
            if manager and getattr(manager, "_pending_remote_agent_response", None):
                return True
            if getattr(app, "_web_stream_chat_id", None) or getattr(app, "ptt_active", False):
                return True
            from distr.core.notification_routing import _all_activity
            latest = max(_all_activity().values(), default=0)
            age = time.time() - latest
            if age >= 0:
                gate.last_signal = max(gate.last_signal, gate.clock() - age)
            return False
        gate = SpeechTurnGate(busy=busy)
        app._speech_turn_gate = gate
    return gate


def submit_background(app, data):
    source = data.get("speech_source") or "background:notification"
    held_at = data.get("_speech_held_at", gate_for(app).clock())
    payload = {**data, "speech_source": source, "_turn_gate_released": True, "_speech_held_at": held_at}
    def release():
        # Timers enqueue only. Delivery and focus selection stay on the app loop.
        app.agent_event_queue.put(("background_speech_ready", {**payload, "_turn_gate_signal_at": gate_for(app).last_signal}))
    return gate_for(app).submit(data.get("text", ""), release, source=source, held_at=held_at)


def deliver_focused(app, data):
    from distr.core.notification_routing import choose_notification_route
    route = choose_notification_route(telegram_manager=getattr(app, "telegram_manager", None), allow_telegram=True)
    surface = route.surface if route else None
    if surface == "desktop":
        app._send_command_to_agent("speak_text_directly", data)
    elif surface == "remote":
        app._evt_send_to_remote(data)
    elif surface == "telegram":
        app._evt_send_to_telegram({**data, "force_telegram": True})
