"""Read-only, model-independent timing evidence for Cutroom directors."""
from pathlib import Path
import math
import subprocess

RATE = 16000


def _pcm(path: Path):
    import numpy as np

    raw = subprocess.check_output([
        "ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist", "file,pipe",
        "-i", str(path), "-map", "0:a:0", "-vn", "-ac", "1", "-ar", str(RATE),
        "-t", "601", "-f", "f32le", "-"], timeout=90, stderr=subprocess.PIPE)
    samples = np.frombuffer(raw, dtype="<f4")
    if not len(samples) or len(samples) > 600 * RATE:
        raise ValueError("Choose a nonempty soundtrack of up to ten minutes.")
    return samples


def compare_audio(master, output, fps):
    """Windowed correlation. Positive lag means the exported sound is late."""
    import numpy as np
    from scipy.signal import correlate

    windows = []
    margin = RATE // 3
    for start in range(0, len(master), RATE):
        ref = master[start:start + RATE]
        if len(ref) < RATE // 10 or np.max(np.abs(ref)) < 0.0001:
            continue
        left = max(0, start - margin)
        test = output[left:start + len(ref) + margin]
        if len(test) < len(ref):
            windows.append(dict(at_s=start / RATE, status="missing"))
            continue
        dot = correlate(test, ref, mode="valid", method="fft")
        energy = np.r_[0., np.cumsum(test.astype(float)**2)]
        denom = np.sqrt(energy[len(ref):] - energy[:-len(ref)]) * np.linalg.norm(ref)
        scores = dot / np.maximum(denom, 1e-12)
        peak = int(scores.argmax())
        lag = (peak + left - start) / RATE
        status = "uncertain" if scores[peak] < .75 else "late" if lag*fps > .5 else "early" if lag*fps < -.5 else "aligned"
        windows.append(dict(at_s=start / RATE, lag_ms=round(1000*lag, 3),
                            score=round(float(scores[peak]), 4), status=status))
    delta = (len(output)-len(master))/RATE
    return dict(windows=windows, decoded_duration_delta_s=round(delta, 5),
                aligned=bool(windows) and abs(delta)*fps <= 1 and all(w["status"]=="aligned" for w in windows))


def frame_map(anchors):
    """Map output frame boundaries to source boundaries without moving the audio."""
    if len(anchors)<2 or any(len(pair)!=2 or any(type(i) is not int or i<0 for i in pair) for pair in anchors):
        raise ValueError("Supply at least two nonnegative [output frame, source frame] pairs.")
    spans=[]
    for (a,b),(x,y) in zip(anchors,anchors[1:]):
        if x<=a or y<=b:
            raise ValueError("Both frame sequences must increase strictly.")
        spans.append(dict(start=a, stop=x, source_start=b, source_stop=y,
                          source_frames_per_output_frame=round((y-b)/(x-a), 5)))
    return spans


def analyze(audio, markers, fps, video=None, anchors=None):
    import numpy as np

    if not math.isfinite(fps) or not 1 <= fps <= 240:
        raise ValueError("Invalid frames per second.")
    samples = _pcm(audio)
    duration = len(samples)/RATE
    cues=[]
    for marker in markers:
        t = float(marker["time"])
        frame = math.floor(t*fps+.5)
        i = round(t*RATE)
        part = samples[max(0,i-RATE//20):i+RATE//20] if 0<=t<=duration else []
        peak = (max(0,i-RATE//20)+int(np.argmax(np.abs(part))))/RATE if len(part) else None
        cues.append(dict(title=marker.get("title"), time_s=t, frame=frame,
                         local_amplitude_peak_s=round(peak,5) if peak is not None and max(abs(part))>1e-5 else None))
    result=dict(fps=fps,duration_s=duration,cues=cues,retime_spans=frame_map(anchors) if anchors else [],
                note="Local peaks are not semantic events. Inspect the action at each cue. End frames are exclusive.")
    if video:
        try:
            output=_pcm(video)
        except subprocess.CalledProcessError:
            result["audio_check"]=dict(aligned=False,status="missing or unreadable audio")
        else:
            result["audio_check"]=compare_audio(samples,output,fps)
    return result


def conform_picture(source: Path, destination: Path, anchors, fps: float):
    """Write a silent, frame-exact review clip. Keep the master on its own clock."""
    import cv2
    import tempfile

    spans = frame_map(anchors)
    if not math.isfinite(fps) or not 1 <= fps <= 240 or anchors[0][0] or anchors[-1][0] > fps*600:
        raise ValueError("Start at output frame zero and limit the preview to ten minutes.")
    if destination.exists():
        raise FileExistsError(destination)
    cap = cv2.VideoCapture(str(source))
    try:
        ok, frame = cap.read()
        if not ok:
            raise ValueError("No decodable picture.")
        h, w = frame.shape[:2]
        with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
            staged = Path(tmp) / "preview.mp4"
            cmd = ["ffmpeg", "-v", "error", "-nostdin", "-f", "rawvideo", "-pix_fmt", "bgr24",
                   "-s", f"{w}x{h}", "-framerate", str(fps), "-i", "pipe:0", "-an", "-c:v",
                   "libx264", "-pix_fmt", "yuv420p", "-crf", "14", str(staged)]
            with subprocess.Popen(cmd, stdin=subprocess.PIPE) as proc:
                current = 0
                for span in spans:
                    count = span["stop"] - span["start"]
                    length = span["source_stop"] - span["source_start"]
                    for i in range(count):
                        target = span["source_start"] + min(length-1, (2*i*length+count)//(2*count))
                        while current < target:
                            ok, frame = cap.read()
                            if not ok:
                                raise ValueError(f"Source ends before requested frame {target}.")
                            current += 1
                        proc.stdin.write(frame.tobytes())
                proc.stdin.close()
                if proc.wait(timeout=90):
                    raise RuntimeError("Picture encoding failed.")
            destination.hardlink_to(staged)
    finally:
        cap.release()
    return spans


def reference_windows(video, planning, shots, radius_s=.75):
    """Find candidate frames by composition near each shot. Never certify identity."""
    import cv2
    import numpy as np

    def features(frame):
        small = cv2.resize(frame, (64, 36), interpolation=cv2.INTER_AREA)
        return cv2.GaussianBlur(small, (5, 5), 1)

    references = []
    for shot in shots:
        name = shot.get("start_frame")
        if not name or not all(c.isalnum() or c in "_-" for c in name):
            continue
        file = planning / (name + ".png")
        if file.is_symlink() or not file.is_file():
            continue
        img = cv2.imread(str(file))
        if img is not None:
            references.append((shot["start_s"], name, features(img)))
    if not references:
        return {}
    cap = cv2.VideoCapture(str(video))
    try:
        rate = cap.get(cv2.CAP_PROP_FPS)
        if not 1 <= rate <= 240:
            raise ValueError("Video frame rate unavailable.")
        radius = round(rate * radius_s)
        windows = []
        for time, name, ref in references:
            target = math.floor(time * rate + .5)
            windows.append((target, ref, dict(reference=name, target_frame=target, candidate=None)))
        last = min(max(t for t, _, _ in windows)+radius, round(rate*600))
        previous = None
        cuts = []
        for index in range(last+1):
            ok, frame = cap.read()
            if not ok:
                break
            view = features(frame)
            if previous is not None:
                cuts.append((round(float(cv2.absdiff(view, previous).mean()), 2), index))
            previous = view
            for target, ref, row in windows:
                if abs(target-index) > radius:
                    continue
                error = round(float(np.mean(cv2.absdiff(ref, view))), 3)
                best = row["candidate"]
                if index == target:
                    row["target_error"] = error
                if best is None or (error, abs(index-target)) < (best["error"], abs(best["delta_frames"])):
                    row["candidate"] = dict(frame=index, delta_frames=index-target, error=error)
        return dict(source_fps=rate, comparisons=[row for _, _, row in windows],
                    largest_changes=[i for _, i in sorted(cuts, reverse=True)[:10]],
                    interpretation="Nearest composition by blurred RGB error. Inspect candidates for identity and action before retiming.")
    finally:
        cap.release()


def reference_bundle(planning, shots, keys):
    """Resolve ordered character and action references from this board only."""
    import hashlib
    from PIL import Image

    allowed = {shot.get(field) for shot in shots for field in ("start_frame", "mid_frame", "end_frame")}
    result = []
    seen = set()
    for key in keys:
        if not key or key not in allowed or not all(c.isalnum() or c in "_-" for c in key):
            raise ValueError("Reference must belong to this storyboard.")
        path = planning / (key + ".png")
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Missing storyboard image {key}.")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest in seen:
            raise ValueError("Duplicate reference image.")
        seen.add(digest)
        with Image.open(path) as img:
            img.verify()
            result.append(dict(slot=len(result)+1, key=key, width=img.width, height=img.height, sha256=digest))
    return result


def motion_envelope(master, fps):
    """One compressed RMS animation value per output frame, sampled without cumulative rounding."""
    import numpy as np

    if not math.isfinite(fps) or not 1 <= fps <= 240:
        raise ValueError("Invalid frame rate.")
    pcm = _pcm(master)
    starts = np.rint(np.arange(math.ceil(len(pcm)*fps/RATE))*RATE/fps).astype(int)
    starts = starts[starts < len(pcm)]
    rms = np.sqrt(np.add.reduceat(pcm.astype(float)**2, starts) / np.diff(np.r_[starts, len(pcm)]))
    return np.sqrt(np.clip(rms / max(1e-6, np.percentile(rms, 96)), 0, 1)).round(5).tolist()
