"""Optional local English phone recognition for avatar Fish Audio playback."""
from __future__ import annotations

import asyncio
from functools import lru_cache
import logging
from time import monotonic
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

# Peacockery/hubert-base-phoneme-en ARPAbet vocabulary, in classifier order.
# Diphthongs have two distinct lip targets within one CTC emission.
_PHONES = "ɑ æ ʌ ɔ aʊ aɪ b ʃ d ð ɛ ɜ eɪ f ɡ h ɪ i ʒ k l m n ŋ oʊ ɔɪ p ɹ s ʃ t θ ʊ u v w j z ʒ".split()
MODEL = Path.home() / ".decisions/models/hubert-phones-en.onnx"


@lru_cache(maxsize=1)
def _session():
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = 3
    return ort.InferenceSession(str(MODEL), options, providers=["CPUExecutionProvider"])


def _enabled():
    """Return the target folder or False for a mouthless skin."""
    if not MODEL.is_file():
        return False
    from distr.core.settings import load_settings_from_db
    from distr.core.paths import AVATARS_DIR
    from distr.core.skin_discovery import get_skin_by_name
    skin = load_settings_from_db().get("selected_oracle")
    if not skin or Path(skin).name != skin:
        return False
    result = get_skin_by_name(AVATARS_DIR, skin)
    if result:
        config = result[1]
        if config.type == "3d" or (config.lip_sync and config.lip_sync.enabled):
            return skin
    return False


def _intervals(ids, duration):
    # Collapse only consecutive repeats. Blanks separate repeated sounds.
    peaks = []
    last = None
    for i, token in enumerate(ids):
        if token < len(_PHONES):
            if token == last:
                peaks[-1][1] = i
            else:
                peaks.append([i, i, _PHONES[token]])
        last = token
    centers = [(.5 * (a + b) + .5) * .02 for a, b, _ in peaks]
    result = []
    for i, (_, _, label) in enumerate(peaks):
        center = centers[i]
        left = max(0., center - .095, (center + centers[i-1]) / 2 if i else 0.)
        right = min(duration, center + .105,
                    (center + centers[i+1]) / 2 if i+1 < len(peaks) else duration)
        if len(label) == 2:
            split = left + .58 * (right - left)
            result.append((left, split, label[0]))
            left = split
        result.append((left, right, label[-1]))
    return result


def recognize(pcm, rate):
    from scipy.signal import resample_poly

    audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    duration = len(audio) / rate
    if duration < .08 or np.max(np.abs(audio)) < 250:
        return []
    audio = resample_poly(audio, 16000, rate)
    audio = (audio - audio.mean()) / max(float(audio.std()), 1.)
    scores = _session().run(None, {"audio": audio[None]})[0][0]
    return _intervals(scores.argmax(axis=1).tolist(), duration)


async def timed_frames(stream, rate, cancelled):
    """Preserve transport frames and stamp each block's first frame with local timing."""
    model_ready = MODEL.is_file()
    try:
        active = await asyncio.to_thread(_enabled) if model_ready else False
    except Exception:
        logger.warning("Fish phone settings unavailable", exc_info=True)
        active = False
    last_check = monotonic()
    history = b""
    pending = []
    # Keep context on both sides, but emit each source sample exactly once.
    block, lookahead = 40, 10  # 20 ms frames
    async for frame in stream:
        if cancelled():
            return
        if model_ready and (monotonic() - last_check) >= 0.5:
            last_check = monotonic()
            try:
                now_active = await asyncio.to_thread(_enabled)
                if now_active != active:
                    active = now_active
                    if pending:
                        for item in pending:
                            if cancelled():
                                return
                            yield item
                        pending.clear()
                    history = b""
            except Exception:
                pass
        if not active:
            yield frame
            continue
        audio = getattr(frame, "audio", None)
        if audio:
            pending.append(frame)
            if len(pending) < block + lookahead:
                continue
        if pending:
            take = block if audio else len(pending)
            pcm = b"".join(f.audio for f in pending)
            released = sum(len(f.audio) for f in pending[:take])
            start = len(history) / (2 * rate)
            stop = start + released / (2 * rate)
            try:
                intervals = await asyncio.to_thread(recognize, history + pcm, rate)
                phones = []
                cursor = start
                for a, b, phone in intervals:
                    if b <= start or a >= stop:
                        continue
                    if a > cursor + .001:
                        phones.append((cursor - start, a - start, "."))
                    cursor = min(b, stop)
                    phones.append((max(a, start) - start, cursor - start, phone))
                if phones and cursor < stop - .001:
                    phones.append((cursor - start, stop - start, "."))
                if phones:
                    pending[0].avatar_phones = phones
                    pending[0].avatar_phone_skin = active
            except Exception:
                logger.warning("Fish phone recognition failed, using audio levels", exc_info=True)
                active = False
                take = len(pending)
            history = pcm[:released][-int(.8 * rate) * 2:]
            for item in pending[:take]:
                if cancelled():
                    return
                yield item
            del pending[:take]
        if not audio:
            yield frame
