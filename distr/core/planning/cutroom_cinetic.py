"""Cinetic Studio for registered Cutroom previews. No user-specified commands or paths."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

from .cutroom_director import source

SCRIPTS = Path(__file__).resolve().parents[4] / ".agents/skills/cinetic-studio/scripts"
REQUEST = re.compile(r"cutroom_cinetic(?: (v[0-9]{3,6}))?")


def direct_request(message):
    """The director already selected the first version and verified its board."""
    direct = re.search(r"(?im)^\s*/cinetic\b(.*)", message)
    if not direct:
        return None
    versions = re.findall(r"\bv[0-9]{3,6}\b", direct[1])
    return "cutroom_cinetic" + (" " + versions[1] if len(versions) > 1 else "")


def _run(script, *args, cwd):
    tool = SCRIPTS / script
    if not tool.is_file():
        raise FileNotFoundError("Install Cinetic Studio in the workspace .agents/skills directory.")
    result = subprocess.run([sys.executable, "-I", "-B", str(tool), *map(str, args)],
                            cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, timeout=90)
    return result.returncode


def _inspect(video, version):
    # Only bundled scripts run. Put proof files in an isolated temporary folder.
    with TemporaryDirectory(prefix="cutroom-check-") as folder:
        work = Path(folder)
        with video.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        code = _run("review.py", video, "--strict-cadence", "--web", "--max-peak", "-1",
                    "--out", work / "proof", cwd=work)
        path = work / "proof/report.json"
        if code not in (0, 1) or not path.is_file():
            raise ValueError("Cinetic export check failed. Check FFmpeg and the registered preview.")
        report = json.loads(path.read_text())
        if code and not report.get("errors"):
            raise ValueError("Cinetic export check did not finish.")
        motion = work / "motion.json"
        if _run("study.py", video, "--tracking", "on", "--out", motion, cwd=work):
            raise ValueError("Cinetic motion analysis failed. Check OpenCV and FFmpeg.")
        study = json.loads(motion.read_text())[0]
        if report["frames"] != study["frames"]:
            raise ValueError("Cinetic frame counts disagree.")
        return dict(version=version, sha256=digest, frames=report["frames"], fps=report["fps"],
                    audio=report.get("audio"), errors=report.get("errors", [])[:10],
                    cadence={k:v[:16] for k,v in report["inspect"].items() if isinstance(v,list)},
                    motion={k:v[:16] if isinstance(v,list) else v for k,v in study.items()
                            if k in ("tracked_fraction","scale_runs","nearby_reversals","changes",
                                     "quiet_tail_seconds","median_changed_fraction")})


def check(planning, item_id, version, compare=None):
    current, name = source(planning, item_id, version)
    inputs = [(current, name)]
    if compare and compare != name:
        inputs.append(source(planning, item_id, compare))
    return dict(previews=[_inspect(*pair) for pair in inputs],
                limitation="Tracking covers a fraction of motion. Compare flagged frames visually. "
                           "Audio stream offset does not measure acting or sync to a reference.")


def extract_qa_pins(planning_dir: Path, board_id: int, version: str) -> list[dict]:
    """Run local $0 cadence + optical-flow seam check on a final render and return timeline ruler pins."""
    import cv2
    import numpy as np

    pdir = Path(planning_dir)
    vdir = pdir / "final-renders" / f"board-{int(board_id)}" / str(version)
    final_mp4 = vdir / "final.mp4"
    pins_path = vdir / "qa_pins.json"
    if not final_mp4.is_file():
        return []

    pins: list[dict] = []
    cap = cv2.VideoCapture(str(final_mp4))
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 24.0)
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        prev_gray = None
        deltas: list[tuple[int, float]] = []
        for idx in range(total):
            ok, bgr = cap.read()
            if not ok:
                break
            gray = cv2.cvtColor(cv2.resize(bgr, (160, 90)), cv2.COLOR_BGR2GRAY).astype(np.float32)
            if prev_gray is not None:
                diff = float(np.mean(np.abs(gray - prev_gray)) / 255.0)
                deltas.append((idx, diff))
            prev_gray = gray

        if deltas:
            vals = np.array([d for _, d in deltas], dtype=np.float32)
            med = float(np.median(vals))
            mad = float(np.median(np.abs(vals - med))) or 0.005
            spike_thresh = max(0.18, med + 8.0 * mad)
            last_pin_frame = -int(fps)
            for idx, diff in deltas:
                if diff >= spike_thresh and (idx - last_pin_frame) >= int(fps * 0.5):
                    t = round(idx / fps, 3)
                    pins.append({
                        "id": f"qa-spike-{idx}",
                        "frame": idx,
                        "time_s": t,
                        "severity": "error" if diff >= spike_thresh * 1.4 else "warn",
                        "category": "seam_or_flash",
                        "message": f"Abrupt frame delta ({diff:.3f}) at F{idx:03d} ({t:.2f}s)",
                        "suggested_patch": [round(max(0.0, t - 0.75), 2), round(min(total / fps, t + 1.25), 2)],
                    })
                    last_pin_frame = idx
    finally:
        cap.release()

    # Merge any existing Cinetic report.json findings if present
    cinetic_report = vdir / "cinetic" / "report.json"
    if cinetic_report.is_file():
        try:
            rep = json.loads(cinetic_report.read_text(encoding="utf-8"))
            fps_r = float(rep.get("fps") or 24.0)
            dur_r = float(rep.get("seconds") or 10.0)
            insp = rep.get("inspect") or {}
            for fidx in (insp.get("isolated_spikes") or [])[:8]:
                t = round(int(fidx) / fps_r, 3)
                pins.append({
                    "id": f"cinetic-spike-{fidx}",
                    "frame": int(fidx),
                    "time_s": t,
                    "severity": "warn",
                    "category": "cinetic_spike",
                    "message": f"Cinetic isolated spike at F{int(fidx):03d} ({t:.2f}s)",
                    "suggested_patch": [round(max(0.0, t - 0.5), 2), round(min(dur_r, t + 1.5), 2)],
                })
            for run in (insp.get("possible_doubled_frames") or [])[:6]:
                fidx = int(run[0] if isinstance(run, list) else run)
                t = round(fidx / fps_r, 3)
                pins.append({
                    "id": f"cinetic-dup-{fidx}",
                    "frame": fidx,
                    "time_s": t,
                    "severity": "warn",
                    "category": "doubled_frame",
                    "message": f"Possible doubled/frozen frame at F{fidx:03d} ({t:.2f}s)",
                    "suggested_patch": [round(max(0.0, t - 0.5), 2), round(min(dur_r, t + 1.5), 2)],
                })
        except Exception:
            pass

    # Deduplicate by frame proximity
    pins.sort(key=lambda p: (p["time_s"], 0 if p["severity"] == "error" else 1))
    deduped: list[dict] = []
    for pin in pins:
        if deduped and abs(pin["time_s"] - deduped[-1]["time_s"]) < 0.25:
            continue
        deduped.append(pin)

    pins_path.write_text(json.dumps(deduped, indent=2), encoding="utf-8")
    return deduped

