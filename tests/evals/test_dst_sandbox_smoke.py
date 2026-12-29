"""Phase 1 smoke tests: hermetic DST sandbox isolation and deterministic seed replay."""
from __future__ import annotations

from pathlib import Path

from distr.core.evals.dst_sandbox import EverydayDSTSandbox


def test_dst_sandbox_is_hermetic_and_deterministic():
    def _run_once(seed: int):
        with EverydayDSTSandbox(seed=seed) as sb:
            shot = sb.create_sample_image("Desktop/Screenshot 2026-12-19 at 09.42.08.png")
            sb.drop_file_on_oracle(shot, is_image=True)
            md_dest = sb.downloads / "routine.md"
            trace = sb.run_turn(
                user_prompt="Extract the routine from that screenshot into an MD table in my Downloads folder.",
                surface="desktop_voice",
                planned_tools=[
                    {
                        "tool_name": "call_domain_tool",
                        "arguments": {
                            "tool_name": "vision_analyzer",
                            "arguments": {"file_path": str(shot)},
                        },
                        "latency_sec": 8.0,
                    },
                    {
                        "tool_name": "file_operations",
                        "arguments": {
                            "operation": "create",
                            "path": str(md_dest),
                            "content": "| Time | Activity |\n|---|---|\n| 06:00 | Run |\n",
                        },
                        "latency_sec": 0.4,
                    },
                ],
            )
            assert str(sb.home) not in str(Path.home()) or str(sb.home).startswith(str(Path("/var"))) or "dst_seed_" in str(sb.home)
            assert md_dest.is_file()
            return (trace.assistant_reply, trace.guard_verdict, len(trace.tool_calls), sb.clock.now())

    r1 = _run_once(42)
    r2 = _run_once(42)
    assert r1 == r2
    assert r1[1] == ""
    assert r1[2] == 2
