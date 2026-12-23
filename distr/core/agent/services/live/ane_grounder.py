"""Local Apple Neural Engine (Vision) OCR Grounder & Speculative Pre-Grounder for Basejump.

Eliminates 800-2,000 ms cloud vision-grounding round-trips on macOS by locating visible
text targets (tabs, buttons, menu items, links, email rows) in ~15-30 ms locally on the
Apple Neural Engine via `native/ane_ocr/dist/decisionsai-ane-ocr`, with 0 cloud tokens.

Also provides `SpeculativeTargetCache` so partial transcripts from `EarlyTranscriber` can
pre-ground targets while the user is still speaking (0 ms lookup on turn submit).
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import difflib
import hashlib
import json
import logging
from multiprocessing import shared_memory
import os
from pathlib import Path
import platform
import re
import socket
import subprocess
import tempfile
import threading
import time
from typing import Any, Mapping, Sequence

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[5]
_DEFAULT_ANE_BIN = _REPO_ROOT / "native" / "ane_ocr" / "dist" / "decisionsai-ane-ocr"
_WORD_RE = re.compile(r"[a-z0-9]+")
_ACTION_TARGET_RE = re.compile(
    r"(?i)\b(?:click|press|tap|open|select|switch\s+to|focus|check|highlight|point\s+to)\s+(?:on\s+)?(?:the\s+)?([^\.,!?\n]{2,64})"
)


def ane_ocr_binary_path() -> Path:
    env_bin = os.environ.get("DECISIONS_ANE_OCR_BIN", "").strip()
    if env_bin:
        return Path(os.path.expanduser(env_bin))
    return _DEFAULT_ANE_BIN


def is_ane_grounder_available() -> bool:
    if platform.system() != "Darwin":
        return False
    if os.environ.get("DECISIONS_BASEJUMP_ANE_GROUNDER", "true").strip().lower() in {
        "0",
        "false",
        "no",
        "off",
    }:
        return False
    return ane_ocr_binary_path().is_file()


def _norm_tokens(text: str) -> list[str]:
    stop = {
        "the", "a", "an", "button", "tab", "link", "icon", "field", "menu", "item", "row",
        "mail", "email", "message", "thread", "page", "window", "app",
    }
    raw = _WORD_RE.findall(str(text or "").lower())
    filtered = [t for t in raw if t not in stop]
    return filtered or raw


def score_ocr_label_match(query: str, label: str) -> float:
    """Return a 0.0..1.0 semantic token match score between a target query and an OCR text box."""
    q_clean = " ".join(_WORD_RE.findall(str(query or "").lower()))
    l_clean = " ".join(_WORD_RE.findall(str(label or "").lower()))
    if not q_clean or not l_clean:
        return 0.0
    if q_clean == l_clean:
        return 1.0
    q_toks = _norm_tokens(query)
    l_toks = _norm_tokens(label)
    if not q_toks or not l_toks:
        return 0.0
    q_joined = " ".join(q_toks)
    l_joined = " ".join(l_toks)
    if q_joined == l_joined:
        return 0.98
    if q_joined in l_joined:
        coverage = len(q_joined) / max(1, len(l_joined))
        return round(0.84 + 0.13 * min(1.0, coverage), 4)
    if l_joined in q_joined and len(l_toks) >= 2:
        coverage = len(l_joined) / max(1, len(q_joined))
        return round(0.74 + 0.14 * min(1.0, coverage), 4)
    q_set = set(q_toks)
    l_set = set(l_toks)
    inter = len(q_set & l_set)
    if inter > 0:
        recall = inter / len(q_set)
        precision = inter / len(l_set)
        f1 = (2.0 * recall * precision) / max(1e-9, recall + precision)
        return round(f1 * 0.92, 4)
    # Tight 1-char OCR typo tolerance (e.g. "DecisionsAl" vs "DecisionsAI", "Credlts" vs "Credits")
    if len(q_joined) >= 4 and len(l_joined) >= 4:
        ratio = difflib.SequenceMatcher(None, q_joined, l_joined).ratio()
        if ratio >= 0.80:
            return round(ratio * 0.92, 4)
    return 0.0


@dataclass(frozen=True)
class LocalGroundedCandidate:
    label: str
    x: int
    y: int
    width: int
    height: int
    confidence: float
    ocr_ms: float
    via: str = "ane_ocr"


class AneOcrGrounder:
    """Fast local Apple Neural Engine OCR grounder with persistent UDS daemon & frame-hash cache."""

    def __init__(self, *, sock_path: str | None = None, cache_max: int = 8) -> None:
        self._sock_path = sock_path or f"/tmp/dai-ane-ocr-{os.getpid()}.sock"
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._box_cache: OrderedDict[str, tuple[float, list[dict[str, Any]]]] = OrderedDict()
        self._cache_max = max(2, int(cache_max))
        self._shm: shared_memory.SharedMemory | None = None
        self._shm_capacity: int = 0
        self._shm_supported: bool = True

    def _ensure_daemon_locked(self) -> bool:
        binary = ane_ocr_binary_path()
        if not binary.is_file():
            return False
        if self._proc is not None and self._proc.poll() is None and os.path.exists(self._sock_path):
            return True
        self._stop_locked()
        self._proc = subprocess.Popen(
            [str(binary), "--socket", self._sock_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            if os.path.exists(self._sock_path):
                return True
            time.sleep(0.01)
        return False

    def _close_shm_locked(self) -> None:
        if self._shm is not None:
            try:
                self._shm.close()
            except Exception:
                pass
            try:
                self._shm.unlink()
            except Exception:
                pass
            self._shm = None
            self._shm_capacity = 0

    def _ensure_shm_locked(self, byte_size: int) -> shared_memory.SharedMemory | None:
        if byte_size <= 0:
            return None
        if self._shm is not None and self._shm_capacity >= byte_size:
            return self._shm
        self._close_shm_locked()
        try:
            # Allocate with modest headroom to avoid reallocating on minor window resizes
            alloc = max(byte_size, 4 * 1024 * 1024)
            self._shm = shared_memory.SharedMemory(create=True, size=alloc)
            self._shm_capacity = alloc
            return self._shm
        except Exception:
            self._shm = None
            self._shm_capacity = 0
            return None

    def _stop_locked(self) -> None:
        self._close_shm_locked()
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=1.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        try:
            if os.path.exists(self._sock_path):
                os.unlink(self._sock_path)
        except OSError:
            pass

    def close(self) -> None:
        with self._lock:
            self._stop_locked()

    def _send_daemon_request_locked(self, req: dict[str, Any], *, timeout_s: float = 2.0) -> dict[str, Any] | None:
        if not self._ensure_daemon_locked():
            return None
        payload = (json.dumps(req) + "\n").encode("utf-8")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(timeout_s)
                s.connect(self._sock_path)
                s.sendall(payload)
                buf = bytearray()
                while not buf.endswith(b"\n"):
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    buf.extend(chunk)
            return json.loads(buf.decode("utf-8").strip())
        except Exception:
            self._stop_locked()
            return None

    def _query_daemon_locked(self, image_path: str, *, accurate: bool = False, timeout_s: float = 2.0) -> dict[str, Any] | None:
        return self._send_daemon_request_locked(
            {"op": "ocr", "image_path": image_path, "accurate": accurate},
            timeout_s=timeout_s,
        )

    def _query_daemon_shm_locked(self, pil_image: Any, *, accurate: bool = False, timeout_s: float = 2.0) -> dict[str, Any] | None:
        if not self._shm_supported:
            return None
        if not self._ensure_daemon_locked():
            return None
        rgba = pil_image if getattr(pil_image, "mode", None) == "RGBA" else pil_image.convert("RGBA")
        raw = rgba.tobytes()
        nbytes = len(raw)
        shm = self._ensure_shm_locked(nbytes)
        if shm is None:
            return None
        shm.buf[:nbytes] = raw
        shm_name = shm.name if shm.name.startswith("/") else f"/{shm.name}"
        resp = self._send_daemon_request_locked(
            {
                "op": "ocr_shm",
                "shm_name": shm_name,
                "width": int(rgba.width),
                "height": int(rgba.height),
                "bytes_per_row": int(rgba.width) * 4,
                "accurate": accurate,
            },
            timeout_s=timeout_s,
        )
        if isinstance(resp, dict) and resp.get("ok"):
            return resp
        if isinstance(resp, dict) and resp.get("error") == "invalid_image_path":
            # Older binary without ocr_shm support; remember and fall back cleanly
            self._shm_supported = False
        return None

    def scan_image(self, image_or_path: Any, *, accurate: bool = False) -> tuple[list[dict[str, Any]], float]:
        """Return `(ocr_boxes, ocr_ms)` for a PIL Image or image file path."""
        if not is_ane_grounder_available():
            return [], 0.0

        tmp_path: str | None = None
        is_file_input = isinstance(image_or_path, (str, Path))
        if is_file_input:
            img_path = str(image_or_path)
            try:
                st = os.stat(img_path)
                cache_key = f"file:{img_path}:{st.st_mtime_ns}:{st.st_size}:{int(accurate)}"
            except OSError:
                return [], 0.0
        else:
            # PIL Image
            raw_sig = hashlib.blake2b(image_or_path.resize((64, 36)).tobytes(), digest_size=12).hexdigest()
            cache_key = f"pil:{image_or_path.width}x{image_or_path.height}:{raw_sig}:{int(accurate)}"
            with self._lock:
                cached = self._box_cache.get(cache_key)
                if cached is not None:
                    self._box_cache.move_to_end(cache_key)
                    return cached[1], 0.05
            img_path = ""

        try:
            with self._lock:
                cached = self._box_cache.get(cache_key)
                if cached is not None:
                    self._box_cache.move_to_end(cache_key)
                    return cached[1], 0.05

                resp: dict[str, Any] | None = None
                if not is_file_input:
                    resp = self._query_daemon_shm_locked(image_or_path, accurate=accurate)
                if resp is None:
                    if not is_file_input and not img_path:
                        fd, tmp_path = tempfile.mkstemp(prefix="dai-ane-", suffix=".png")
                        os.close(fd)
                        image_or_path.save(tmp_path, format="PNG", compress_level=1)
                        img_path = tmp_path
                    resp = self._query_daemon_locked(img_path, accurate=accurate)
                if resp is None:
                    # One-shot fallback if daemon socket unavailable
                    cmd = [str(ane_ocr_binary_path()), "--image", img_path]
                    if accurate:
                        cmd.append("--accurate")
                    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3.0)
                    if proc.returncode != 0 or not proc.stdout.strip():
                        return [], 0.0
                    resp = json.loads(proc.stdout.strip())

                if not isinstance(resp, dict) or not resp.get("ok"):
                    return [], 0.0
                boxes = list(resp.get("boxes") or [])
                ocr_ms = float(resp.get("ocr_ms") or 0.0)
                self._box_cache[cache_key] = (time.monotonic(), boxes)
                while len(self._box_cache) > self._cache_max:
                    self._box_cache.popitem(last=False)
                return boxes, ocr_ms
        except Exception as exc:
            logger.debug("AneOcrGrounder scan failed: %s", exc)
            return [], 0.0
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def ground_target(
        self,
        query: str,
        image_or_path: Any,
        *,
        bounds: Mapping[str, int],
        min_score: float = 0.78,
    ) -> list[LocalGroundedCandidate]:
        """Locate matching text UI targets in screen pixel coordinates locally on Apple Neural Engine."""
        def _match_boxes(boxes: list[dict[str, Any]], ocr_ms: float) -> list[LocalGroundedCandidate]:
            if not boxes:
                return []
            bx = int(bounds.get("x", 0))
            by = int(bounds.get("y", 0))
            bw = max(1, int(bounds.get("width", 1)))
            bh = max(1, int(bounds.get("height", 1)))
            found: list[LocalGroundedCandidate] = []
            for box in boxes:
                txt = str(box.get("text") or "").strip()
                if not txt:
                    continue
                score = score_ocr_label_match(query, txt)
                if score < min_score:
                    continue
                nx = float(box.get("x", 0.0))
                ny = float(box.get("y", 0.0))
                nw = float(box.get("w", 0.0))
                nh = float(box.get("h", 0.0))
                px = bx + int(round((nx + nw * 0.5) * bw))
                py = by + int(round((ny + nh * 0.5) * bh))
                ew = max(8, int(round(nw * bw)))
                eh = max(8, int(round(nh * bh)))
                raw_vconf = max(0.0, min(1.0, float(box.get("confidence", 0.95))))
                conf = round(min(0.99, score * (0.90 + 0.10 * raw_vconf)), 3)
                found.append(
                    LocalGroundedCandidate(
                        label=txt,
                        x=px,
                        y=py,
                        width=ew,
                        height=eh,
                        confidence=conf,
                        ocr_ms=ocr_ms,
                    )
                )
            found.sort(key=lambda m: m.confidence, reverse=True)
            return found

        # Skip ultra-squashed multi-monitor composite strips for accurate OCR (per-display frames handle those).
        is_ultra_wide_strip = False
        try:
            iw = int(getattr(image_or_path, "width", 0) or 0)
            ih = int(getattr(image_or_path, "height", 0) or 0)
            if iw > 0 and ih > 0 and (iw / float(ih)) > 3.2 and ih < 600:
                is_ultra_wide_strip = True
        except Exception:
            pass

        boxes_fast, ms_fast = self.scan_image(image_or_path, accurate=False)
        matches = _match_boxes(boxes_fast, ms_fast)
        if matches and matches[0].confidence >= 0.84:
            return matches

        # Apple Vision .fast frequently mangles small dark-mode UI buttons ("Changelog" -> "CharvJelog");
        # automatically escalate to .accurate on normal single-monitor frames (~60-150ms warm, 0 cloud tokens).
        if not is_ultra_wide_strip:
            boxes_acc, ms_acc = self.scan_image(image_or_path, accurate=True)
            acc_matches = _match_boxes(boxes_acc, ms_acc)
            if acc_matches:
                return acc_matches
        return matches


class SpeculativeTargetCache:
    """Pre-grounds partial speech targets against local AX / ANE OCR before turn submit (0 ms hit)."""

    def __init__(self, *, ttl_s: float = 4.0) -> None:
        self._ttl_s = max(0.5, float(ttl_s))
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[float, LocalGroundedCandidate]] = {}

    @staticmethod
    def extract_candidate_target(partial_transcript: str) -> str | None:
        m = _ACTION_TARGET_RE.search(str(partial_transcript or ""))
        if not m:
            return None
        cand = m.group(1).strip(" \"'.,!?")
        # Stop at conjunctions ("click Mailshot tab and reply" -> "Mailshot tab")
        cand = re.split(r"(?i)\s+(?:and|then|to|with)\s+", cand, maxsplit=1)[0].strip()
        return cand if len(cand) >= 2 else None

    def put(self, query: str, candidate: LocalGroundedCandidate) -> None:
        key = " ".join(_norm_tokens(query))
        if not key:
            return
        with self._lock:
            self._entries[key] = (time.monotonic(), candidate)

    def lookup(self, query: str) -> LocalGroundedCandidate | None:
        key = " ".join(_norm_tokens(query))
        if not key:
            return None
        now = time.monotonic()
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return None
            if (now - item[0]) > self._ttl_s:
                self._entries.pop(key, None)
                return None
            return item[1]

    def preground_from_partial_speech(
        self,
        partial_transcript: str,
        image_or_path: Any,
        *,
        bounds: Mapping[str, int],
        grounder: AneOcrGrounder | None = None,
    ) -> LocalGroundedCandidate | None:
        target = self.extract_candidate_target(partial_transcript)
        if not target:
            return None
        g = grounder or get_default_ane_grounder()
        hits = g.ground_target(target, image_or_path, bounds=bounds)
        if hits:
            self.put(target, hits[0])
            return hits[0]
        return None


_default_ane_grounder: AneOcrGrounder | None = None
_default_speculative_cache = SpeculativeTargetCache()
_grounder_lock = threading.Lock()


def get_default_ane_grounder() -> AneOcrGrounder:
    global _default_ane_grounder
    if _default_ane_grounder is None:
        with _grounder_lock:
            if _default_ane_grounder is None:
                _default_ane_grounder = AneOcrGrounder()
    return _default_ane_grounder


def get_speculative_target_cache() -> SpeculativeTargetCache:
    return _default_speculative_cache


def verify_patch_matches_target(
    query: str,
    image: Any,
    *,
    x: int,
    y: int,
    bounds: Mapping[str, int],
    grounder: AneOcrGrounder | None = None,
    min_score: float = 0.35,
) -> tuple[bool, str]:
    """5ms Pre-Click ANE Text Verification Guard: rejects obvious wrong-row clicks (e.g. 'Kilo' vs 'South Coast').

    Returns `(True, matched_text)` when text under `(x, y)` is consistent with `query` or when OCR
    cannot read text (e.g. icon-only buttons). Returns `(False, seen_text)` only when OCR clearly
    reads unrelated text directly under the proposed click point.
    """
    q_toks = _norm_tokens(query)
    if not q_toks or image is None or not is_ane_grounder_available():
        return True, ""
    bx = int(bounds.get("x", 0))
    by = int(bounds.get("y", 0))
    bw = max(1, int(bounds.get("width", 1)))
    bh = max(1, int(bounds.get("height", 1)))
    iw, ih = getattr(image, "size", (0, 0))
    if iw <= 0 or ih <= 0:
        return True, ""

    rel_x = max(0.0, min(1.0, (float(x) - bx) / float(bw)))
    rel_y = max(0.0, min(1.0, (float(y) - by) / float(bh)))
    cx = int(round(rel_x * iw))
    cy = int(round(rel_y * ih))
    half_w = min(220, max(90, iw // 6))
    half_h = min(48, max(24, ih // 24))
    left = max(0, cx - half_w)
    top = max(0, cy - half_h)
    right = min(iw, cx + half_w)
    bottom = min(ih, cy + half_h)
    if (right - left) < 20 or (bottom - top) < 12:
        return True, ""

    patch = image.crop((left, top, right, bottom))
    g = grounder or get_default_ane_grounder()
    boxes, _ms = g.scan_image(patch)
    if not boxes:
        return True, ""

    best_score = 0.0
    seen_texts: list[str] = []
    for box in boxes:
        txt = str(box.get("text") or "").strip()
        if not txt:
            continue
        seen_texts.append(txt)
        sc = score_ocr_label_match(query, txt)
        if sc > best_score:
            best_score = sc
    if not seen_texts:
        return True, ""
    combined = " ".join(seen_texts)
    best_score = max(best_score, score_ocr_label_match(query, combined))
    if best_score >= min_score:
        return True, combined
    return False, combined[:80]
