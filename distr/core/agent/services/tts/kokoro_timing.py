"""Read the bundled Kokoro v1 duration predictor in the same pass as speech."""
import logging
import tempfile
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)
_DURATION = "/encoder/Gather_output_0"


def load_kokoro(factory, model_path, voices_path):
    # Other exports can use a different encoder. Leave their normal path intact.
    if Path(model_path).name == "kokoro-v1.0.onnx" and hasattr(factory, "from_session"):
        try:
            import onnx
            import onnxruntime as ort

            graph = onnx.load(model_path)
            if len(graph.graph.output) == 1 and any(
                node.op_type == "CumSum" and node.input[0] == _DURATION
                for node in graph.graph.node
            ):
                graph.graph.output.append(onnx.helper.make_tensor_value_info(
                    _DURATION, onnx.TensorProto.INT64, [None]
                ))
                # from_session validates the model path. Never mutate the installed file.
                with tempfile.TemporaryDirectory(prefix="kokoro-timing-") as directory:
                    path = str(Path(directory) / "timed.onnx")
                    onnx.save(graph, path)
                    del graph
                    session = ort.InferenceSession(path, providers=["CPUExecutionProvider"])
                    engine = factory.from_session(session, str(voices_path))
                    engine.avatar_timing = True
                    return engine
        except Exception:
            logger.warning("Kokoro duration output unavailable, using audio levels", exc_info=True)
    return factory(model_path, voices_path)


def phone_intervals(chars, durations, samples, bounds, offset, rate):
    """Map padded encoder ticks into the trimmed, concatenated PCM clock."""
    if len(durations) != len(chars) + 2 or sum(durations) <= 0:
        return []
    edges = np.cumsum(durations) * (samples / sum(durations))
    edges = (np.clip(edges, *bounds) - bounds[0] + offset) / rate
    result = []
    start = float(edges[0])
    for char, end in zip(chars, edges[1:]):
        if char in "ˈˌ":
            continue
        if end > start:
            if char == "ː" and result:
                result[-1] = (result[-1][0], float(end), result[-1][2])
            else:
                result.append((start, float(end), char))
        start = float(end)
    return result


def _resolve_style_vector(
    engine,
    voice: str,
    token_len: int,
    style_blend: tuple[str, float] | None = None,
):
    """Return the Kokoro 256-dim style vector, optionally blended with a mood voice."""
    base_style = engine.get_voice_style(voice)[token_len]
    if not style_blend:
        return base_style
    secondary_voice, weight = style_blend
    weight = max(0.0, min(0.5, float(weight or 0.0)))
    if not secondary_voice or weight <= 0.0 or secondary_voice == voice:
        return base_style
    try:
        secondary_style = engine.get_voice_style(secondary_voice)[token_len]
        return ((1.0 - weight) * base_style + weight * secondary_style).astype(base_style.dtype, copy=False)
    except Exception:
        logger.debug("Kokoro style blend voice %r unavailable; using base voice %r", secondary_voice, voice)
        return base_style


def synthesize(engine, text, voice, speed, lang, *, style_blend: tuple[str, float] | None = None):
    if getattr(engine, "avatar_timing", False) is True:
        try:
            from kokoro_onnx import MAX_PHONEME_LENGTH, SAMPLE_RATE, trim_audio

            phones = engine.tokenizer.phonemize(text, lang)
            parts, timeline, offset = [], [], 0
            for batch in engine._split_phonemes(phones):
                batch = batch[:MAX_PHONEME_LENGTH]
                ids = engine.tokenizer.tokenize(batch)
                chars = [c for c in batch if c in engine.tokenizer.vocab]
                audio, durations = engine.sess.run(None, {
                    "tokens": [[0, *ids, 0]],
                    "style": _resolve_style_vector(engine, voice, len(ids), style_blend),
                    "speed": np.array([speed], dtype=np.float32),
                })
                trimmed, bounds = trim_audio(audio)
                timeline.extend(phone_intervals(chars, durations, len(audio), bounds, offset, SAMPLE_RATE))
                parts.append(trimmed)
                offset += len(trimmed)
            return np.concatenate(parts), SAMPLE_RATE, timeline
        except Exception:
            logger.warning("Kokoro timing unavailable for this utterance", exc_info=True)
    audio, rate = engine.create(text, voice=voice, speed=speed, lang=lang)
    return audio, rate, []
