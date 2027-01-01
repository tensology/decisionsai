"""Native macOS global hotkey registration via Carbon RegisterEventHotKey.

Why this exists:
On macOS, CGEventTap (pynput) delivers modifier-only kCGEventFlagsChanged events
under Accessibility alone, but silently drops kCGEventKeyDown events whenever
Input Monitoring (CGPreflightListenEventAccess) is not granted or Secure Input
is active. Apple's Carbon RegisterEventHotKey API delivers every modifier+key
chord directly to the application's Cocoa/Qt main event loop with zero Input
Monitoring or Accessibility permission required.
"""
from __future__ import annotations

import ctypes
import logging
import sys
from typing import Callable, Iterable, Optional, Set, Tuple

logger = logging.getLogger(__name__)

# Carbon Event constants (FourCC values)
_K_EVENT_CLASS_KEYBOARD = 0x6B657962  # 'keyb'
_K_EVENT_HOT_KEY_PRESSED = 5
_K_EVENT_PARAM_DIRECT_OBJECT = 0x2D2D2D2D  # '----'
_TYPE_EVENT_HOT_KEY_ID = 0x686B6964  # 'hkid'
_HOTKEY_SIGNATURE = 0x44454353  # 'DECS'
_EVENT_NOT_HANDLED_ERR = -9874

# Carbon modifier flags (HIToolbox/Events.h)
_CARBON_MODIFIER_FLAGS: dict[str, int] = {
    "command": 256,   # cmdKey
    "shift": 512,     # shiftKey
    "option": 2048,   # optionKey
    "control": 4096,  # controlKey
}

# macOS hardware virtual key codes (HIToolbox/Events.h)
KEY_TO_DARWIN_VK: dict[str, int] = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7,
    "c": 8, "v": 9, "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16,
    "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "equal": 24,
    "9": 25, "7": 26, "minus": 27, "8": 28, "0": 29, "right_bracket": 30,
    "o": 31, "u": 32, "left_bracket": 33, "i": 34, "p": 35, "l": 37, "j": 38,
    "quote": 39, "k": 40, "semicolon": 41, "backslash": 42, "comma": 43,
    "slash": 44, "n": 45, "m": 46, "period": 47, "grave": 50, "escape": 53,
    "plus": 24,
    "f5": 96, "f6": 97, "f7": 98, "f3": 99, "f8": 100, "f9": 101,
    "f11": 103, "f10": 109, "f12": 111, "f4": 118, "f2": 120, "f1": 122,
    "left_arrow": 123, "right_arrow": 124, "down_arrow": 125, "up_arrow": 126,
}

# Reverse lookup for pynput KeyCode(vk=..., char=None) on macOS (+ Windows bracket/minus/equal VKs).
DARWIN_VK_TO_KEY: dict[int, str] = {
    **{vk: name for name, vk in KEY_TO_DARWIN_VK.items() if name != "plus"},
    219: "left_bracket",
    221: "right_bracket",
    189: "minus",
    187: "equal",
}


class _EventHotKeyID(ctypes.Structure):
    _fields_ = [("signature", ctypes.c_uint32), ("id", ctypes.c_uint32)]


class _EventTypeSpec(ctypes.Structure):
    _fields_ = [("eventClass", ctypes.c_uint32), ("eventKind", ctypes.c_uint32)]


_EVENT_HANDLER_PROC = ctypes.CFUNCTYPE(
    ctypes.c_int32,  # OSStatus
    ctypes.c_void_p,  # EventHandlerCallRef
    ctypes.c_void_p,  # EventRef
    ctypes.c_void_p,  # userData
)


def _load_carbon() -> Optional[ctypes.CDLL]:
    if sys.platform != "darwin":
        return None
    try:
        carbon = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")
        carbon.GetApplicationEventTarget.argtypes = []
        carbon.GetApplicationEventTarget.restype = ctypes.c_void_p

        carbon.InstallEventHandler.argtypes = [
            ctypes.c_void_p,
            _EVENT_HANDLER_PROC,
            ctypes.c_uint32,
            ctypes.POINTER(_EventTypeSpec),
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        carbon.InstallEventHandler.restype = ctypes.c_int32

        carbon.RemoveEventHandler.argtypes = [ctypes.c_void_p]
        carbon.RemoveEventHandler.restype = ctypes.c_int32

        carbon.RegisterEventHotKey.argtypes = [
            ctypes.c_uint32,
            ctypes.c_uint32,
            _EventHotKeyID,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        carbon.RegisterEventHotKey.restype = ctypes.c_int32

        carbon.UnregisterEventHotKey.argtypes = [ctypes.c_void_p]
        carbon.UnregisterEventHotKey.restype = ctypes.c_int32

        carbon.GetEventParameter.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        carbon.GetEventParameter.restype = ctypes.c_int32
        return carbon
    except Exception as exc:
        logger.debug("[CARBON HOTKEY] Carbon framework unavailable: %s", exc)
        return None


def collect_carbon_bindings(listener) -> list[tuple[str, Set[str], str]]:
    """Gather all non-modifier chord bindings from a GlobalPttHotkeyListener."""
    bindings: list[tuple[str, Set[str], str]] = []
    for action_id, getter, enabled in (
        ("__size_down__", listener._get_size_down_combo, bool(listener._on_size_down)),
        ("__size_up__", listener._get_size_up_combo, bool(listener._on_size_up)),
        ("__record_toggle__", listener._get_record_toggle_combo, bool(listener._on_record_toggle)),
    ):
        if enabled and getter:
            try:
                combo = getter()
            except Exception:
                combo = None
            if combo and len(combo) == 2 and combo[1]:
                bindings.append((action_id, listener._modifier_tokens(combo[0]), str(combo[1]).strip().lower()))
    if listener._on_hotkey_action:
        for action_name, combo in listener._load_action_combos().items():
            if combo and len(combo) == 2 and combo[1]:
                bindings.append((action_name, listener._modifier_tokens(combo[0]), str(combo[1]).strip().lower()))
    return bindings


def modifiers_to_carbon_mask(modifiers: Set[str]) -> int:
    mask = 0
    for mod in modifiers:
        mask |= _CARBON_MODIFIER_FLAGS.get(str(mod or "").strip().lower(), 0)
    return mask


class MacOSCarbonHotkeyManager:
    """Register and dispatch native macOS global modifier+key chords via Carbon."""

    def __init__(self, on_trigger: Callable[[str], None]) -> None:
        self._on_trigger = on_trigger
        self._carbon = _load_carbon()
        self._handler_ref: Optional[ctypes.c_void_p] = None
        self._callback_ref = None
        self._hotkey_refs: list[ctypes.c_void_p] = []
        self._id_to_action: dict[int, str] = {}
        self._next_id = 1

    @property
    def available(self) -> bool:
        return self._carbon is not None

    def _ensure_handler_installed(self) -> bool:
        if self._carbon is None:
            return False
        if self._handler_ref is not None:
            return True

        def _handler(_next_handler, event_ref, _user_data) -> int:
            hk_id = _EventHotKeyID()
            status = self._carbon.GetEventParameter(
                event_ref,
                _K_EVENT_PARAM_DIRECT_OBJECT,
                _TYPE_EVENT_HOT_KEY_ID,
                None,
                ctypes.sizeof(_EventHotKeyID),
                None,
                ctypes.byref(hk_id),
            )
            if status != 0 or hk_id.signature != _HOTKEY_SIGNATURE:
                return _EVENT_NOT_HANDLED_ERR
            action_id = self._id_to_action.get(int(hk_id.id))
            if not action_id:
                return _EVENT_NOT_HANDLED_ERR
            try:
                self._on_trigger(action_id)
            except Exception:
                logger.debug("[CARBON HOTKEY] Callback failed for %s", action_id, exc_info=True)
            return 0

        self._callback_ref = _EVENT_HANDLER_PROC(_handler)
        spec = _EventTypeSpec(_K_EVENT_CLASS_KEYBOARD, _K_EVENT_HOT_KEY_PRESSED)
        ref = ctypes.c_void_p()
        target = self._carbon.GetApplicationEventTarget()
        status = self._carbon.InstallEventHandler(
            target, self._callback_ref, 1, ctypes.byref(spec), None, ctypes.byref(ref)
        )
        if status != 0 or not ref.value:
            logger.warning("[CARBON HOTKEY] InstallEventHandler failed (status=%s)", status)
            self._callback_ref = None
            return False
        self._handler_ref = ref
        return True

    def unregister_all(self) -> None:
        if self._carbon is None:
            self._hotkey_refs.clear()
            self._id_to_action.clear()
            return
        for ref in self._hotkey_refs:
            try:
                if ref and ref.value:
                    self._carbon.UnregisterEventHotKey(ref)
            except Exception:
                pass
        self._hotkey_refs.clear()
        self._id_to_action.clear()

    def register_hotkeys(self, bindings: Iterable[Tuple[str, Set[str], str]]) -> int:
        """Replace all registered Carbon hotkeys with *bindings*. Returns count registered."""
        if not self._ensure_handler_installed():
            return 0
        self.unregister_all()
        target = self._carbon.GetApplicationEventTarget()
        seen_chords: set[tuple[int, int]] = set()
        registered = 0
        for action_id, modifiers, key_name in bindings:
            key_norm = str(key_name or "").strip().lower()
            vk = KEY_TO_DARWIN_VK.get(key_norm)
            mod_mask = modifiers_to_carbon_mask(modifiers)
            if vk is None or mod_mask == 0:
                continue
            chord = (vk, mod_mask)
            if chord in seen_chords:
                continue
            seen_chords.add(chord)
            numeric_id = self._next_id
            self._next_id += 1
            hk_id = _EventHotKeyID(_HOTKEY_SIGNATURE, numeric_id)
            ref = ctypes.c_void_p()
            status = self._carbon.RegisterEventHotKey(
                vk, mod_mask, hk_id, target, 0, ctypes.byref(ref)
            )
            if status == 0 and ref.value:
                self._hotkey_refs.append(ref)
                self._id_to_action[numeric_id] = action_id
                registered += 1
            else:
                logger.debug(
                    "[CARBON HOTKEY] Could not register %s (vk=%s mask=%s status=%s)",
                    action_id, vk, mod_mask, status,
                )
        logger.info("[CARBON HOTKEY] Registered %d native macOS global hotkey(s)", registered)
        return registered

    def stop(self) -> None:
        self.unregister_all()
        if self._carbon is not None and self._handler_ref is not None:
            try:
                if self._handler_ref.value:
                    self._carbon.RemoveEventHandler(self._handler_ref)
            except Exception:
                pass
        self._handler_ref = None
        self._callback_ref = None
