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
