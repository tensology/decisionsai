"""Real-world 3-pillar end-to-end verifier (Code, Planning, Cutroom).

Replaces synthetic proxy-only checks with real, deterministic end-to-end checks
across DecisionsAI's three core product surfaces:
  1. Code: multi-file bug fix + CodeGraph explore/blast_radius + real test run + proof bundle.
  2. Planning: real DESIGN.md lint/export + self-contained design-file inspection + gap report.
  3. Cutroom: real ffmpeg render + ffprobe stream/geometry/audio verification.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_code_pillar() -> dict[str, Any]:
    """Run a real multi-file CodeGraph + bug-fix + subprocess test + Proof Bundle check."""
    from distr.core.codegraph.indexer import index_workspace
    from distr.core.codegraph.query import blast_radius, explore
    from distr.core.codegraph.store import GraphStore
    from distr.core.trust.proof import build_proof_bundle, verify_proof_bundle

    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="decisions_p2_code_") as tmp:
        ws = Path(tmp) / "repo"
        ws.mkdir()
        (ws / "pricing.py").write_text(
            "def apply_discount(price: int, pct: int) -> int:\n"
            "    return price + (price * pct // 100)\n",  # intentional bug: + instead of -
            encoding="utf-8",
        )
        (ws / "checkout.py").write_text(
            "from pricing import apply_discount\n\n"
            "def final_total(price: int, pct: int) -> int:\n"
            "    return apply_discount(price, pct)\n",
            encoding="utf-8",
        )
        (ws / "test_checkout.py").write_text(
            "from checkout import final_total\n"
            "assert final_total(100, 10) == 90, f'expected 90, got {final_total(100, 10)}'\n"
            "print('OK')\n",
            encoding="utf-8",
        )

        # 1. Confirm bug fails before fix (-B avoids same-second .pyc cache)
        pre = subprocess.run([sys.executable, "-B", "test_checkout.py"], cwd=str(ws), capture_output=True, text=True)
        bug_reproduced = pre.returncode != 0

        # 2. Index with CodeGraph and verify explore + blast_radius
        st = GraphStore(Path(tmp) / "graph.db")
        try:
            index_workspace(ws, full=True, store=st)
            hits = explore(ws, "apply_discount", store=st)
            br = blast_radius(ws, "apply_discount", store=st)
        finally:
            st.close()

        # 3. Apply real fix and re-run test
        (ws / "pricing.py").write_text(
            "def apply_discount(price: int, pct: int) -> int:\n"
            "    return price - (price * pct // 100)\n",
            encoding="utf-8",
        )
        post = subprocess.run([sys.executable, "-B", "test_checkout.py"], cwd=str(ws), capture_output=True, text=True)
        fixed_ok = post.returncode == 0

        # 4. Build and verify sealed proof bundle
        claims = [
            {
                "kind": "file_hash",
                "statement": "Fixed discount calculation in pricing.py",
                "evidence": {"path": "pricing.py", "sha256": _sha256(ws / "pricing.py")},
            },
            {
                "kind": "test_run",
                "statement": "Checkout regression script passes after fix",
                "evidence": {
                    "command": [sys.executable, "-B", "test_checkout.py"],
                    "expected_exit": 0,
                    "passed": fixed_ok,
                },
            },
        ]
        bundle = build_proof_bundle("phase2-code-pillar", claims, root=ws, register=False)
        verdict = verify_proof_bundle(bundle, execute=True)

        found_hits = hits.get("resolved") or []
        ok = bool(bug_reproduced and fixed_ok and found_hits and br and verdict.get("ok"))
        return {
            "pillar": "code",
            "ok": ok,
            "bug_reproduced": bug_reproduced,
            "fixed_ok": fixed_ok,
            "graph_hits": len(found_hits),
            "proof_verified": bool(verdict.get("ok")),
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }


def verify_planning_pillar(repo_root: str | Path | None = None) -> dict[str, Any]:
    """Run real DESIGN.md lint + export + self-contained design-file inspection + gap detection."""
    from distr.core.design.export import export_css_vars
    from distr.core.design.lint import lint_design_md
    from distr.core.open_pencil import check_pin, find_gaps, inspect_document

    t0 = time.perf_counter()
    root = Path(repo_root) if repo_root else Path(__file__).resolve().parents[3]
    design_md = root / "design" / "DESIGN.md"
    fixture_fig = root / "tests" / "fixtures" / "open_pencil" / "slots.fig"

    lint_res = lint_design_md(design_md)
    css_out = export_css_vars(design_md.read_text(encoding="utf-8"))
    pin = check_pin()

    inspect_ok = False
    gap_count = 0
    if pin.ok and fixture_fig.is_file():
        doc = inspect_document(str(fixture_fig))
        gaps = find_gaps(doc)
        inspect_ok = bool(doc.get("summary", {}).get("pages", 0) >= 1 and gaps.get("counts", {}).get("empty_slots_gap", 0) >= 1)
        gap_count = int(gaps.get("counts", {}).get("untracked_components", 0))

    ok = bool(lint_res.get("ok") and ":root" in css_out and "--" in css_out and pin.ok and inspect_ok)
    return {
        "pillar": "planning",
        "ok": ok,
        "design_lint_ok": bool(lint_res.get("ok")),
        "css_export_bytes": len(css_out.encode("utf-8")),
        "design_cli_pin_ok": pin.ok,
        "design_inspect_ok": inspect_ok,
        "untracked_components_detected": gap_count,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


def verify_cutroom_pillar() -> dict[str, Any]:
    """Render a real 1s 720p H.264 + AAC clip via ffmpeg and verify streams with ffprobe."""
    t0 = time.perf_counter()
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        return {
            "pillar": "cutroom",
            "ok": False,
            "reason": "ffmpeg/ffprobe not installed on PATH",
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    with tempfile.TemporaryDirectory(prefix="decisions_p2_cutroom_") as tmp:
        out_mp4 = Path(tmp) / "cutroom_probe.mp4"
        render = subprocess.run(
            [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=0x111827:s=1280x720:d=1:r=30",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest",
                str(out_mp4),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if render.returncode != 0 or not out_mp4.is_file():
            return {
                "pillar": "cutroom",
                "ok": False,
                "reason": f"ffmpeg failed: {render.stderr.strip()[:200]}",
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }

        probe = subprocess.run(
            [
                ffprobe, "-v", "error",
                "-show_entries", "stream=codec_type,codec_name,width,height:format=duration,size",
                "-of", "json",
                str(out_mp4),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        meta = json.loads(probe.stdout or "{}")
        streams = meta.get("streams") or []
        v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
        a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
        duration = float((meta.get("format") or {}).get("duration") or 0.0)
        size = int((meta.get("format") or {}).get("size") or 0)

        ok = bool(
            v_stream
            and v_stream.get("width") == 1280
            and v_stream.get("height") == 720
            and a_stream is not None
            and duration >= 0.9
            and size > 0
        )
        return {
            "pillar": "cutroom",
            "ok": ok,
            "video_codec": v_stream.get("codec_name") if v_stream else None,
            "resolution": f"{v_stream.get('width')}x{v_stream.get('height')}" if v_stream else None,
            "audio_codec": a_stream.get("codec_name") if a_stream else None,
            "duration_s": round(duration, 2),
            "bytes": size,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }


def run_all_pillars(repo_root: str | Path | None = None) -> dict[str, Any]:
    """Run all three real-world product pillar verifiers and return a single report."""
    results = [
        verify_code_pillar(),
        verify_planning_pillar(repo_root=repo_root),
        verify_cutroom_pillar(),
    ]
    return {
        "ok": all(r["ok"] for r in results),
        "pillars": {r["pillar"]: r for r in results},
    }
