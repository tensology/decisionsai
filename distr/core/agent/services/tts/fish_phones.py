"""Optional local English phone recognition for Hayley's Fish Audio playback."""
from __future__ import annotations

import asyncio
from functools import lru_cache
import logging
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
    if not MODEL.is_file():
        return False
    from distr.core.settings import load_settings_from_db
    return load_settings_from_db().get("selected_oracle") == "hayley"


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
    try:
        active = await asyncio.to_thread(_enabled)
    except Exception:
        logger.warning("Fish phone settings unavailable", exc_info=True)
        active = False
    history = b""
    pending = []
    # Keep context on both sides, but emit each source sample exactly once.
    block, lookahead = 40, 10  # 20 ms frames
    async for frame in stream:
        if cancelled():
            return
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
                    pending[0].avatar_phone_skin = "hayley"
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
