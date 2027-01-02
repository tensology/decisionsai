"""Drive the real everyday chat/tool loop against the recording fake world."""
from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence

from distr.core.evals.real_pipeline_harness import RealPipelineTestEnv, ScriptedStreamTurn

from tests._support.claim_effect.capabilities import EVERYDAY_TOOL_NAMES, EXCLUDED_DEVELOPMENT_TOOLS
from tests._support.claim_effect.coverage import record_coverage
from tests._support.claim_effect.invariants import TurnEvidence, check_invariants
from tests._support.claim_effect.world import FakeWorld


def hypothesis_examples(pre_push: int = 8, nightly: int = 30) -> int:
    profile = (os.environ.get("CLAIM_EFFECT_PROFILE") or "pre-push").strip().lower()
    return nightly if profile in {"nightly", "slow"} else pre_push


def turn_timeout_s() -> float:
    profile = (os.environ.get("CLAIM_EFFECT_PROFILE") or "pre-push").strip().lower()
    return 20.0 if profile in {"nightly", "slow"} else 8.0


@dataclass
class TurnOutcome:
    reply: str
    tool_results: list[dict]
    events: list[tuple[str, Any]]
    world: FakeWorld
    elapsed_s: float
    offered_tools: list[str] = field(default_factory=list)
    files_before: dict[str, str] = field(default_factory=dict)
    files_after: dict[str, str] = field(default_factory=dict)


class EverydayClaimEffectEnv:
    """Real `_generate_response()` loop with everyday tools and a fake world."""

    def __init__(
        self,
        turns: list[ScriptedStreamTurn],
        *,
        surface: str = "chat",
        tool_names: Optional[Sequence[str]] = None,
        timeout_s: Optional[float] = None,
    ) -> None:
        names = list(tool_names or EVERYDAY_TOOL_NAMES)
        blocked = [name for name in names if name in EXCLUDED_DEVELOPMENT_TOOLS]
        if blocked:
            raise ValueError(f"Development-cycle tools are out of scope: {blocked}")
        self.surface = surface
        self.timeout_s = timeout_s if timeout_s is not None else turn_timeout_s()
        self._pipeline = RealPipelineTestEnv(
            turns,
            is_telegram=(surface == "telegram"),
            use_real_loader=True,
            loader_mode="cold",
            tool_names=names,
        )
        self.world: FakeWorld | None = None
        self.home: Path | None = None

    def __enter__(self) -> "EverydayClaimEffectEnv":
        env = self._pipeline.__enter__()
        self.home = env.home
        for folder in ("Desktop", "Downloads", "Documents", "Pictures"):
            (env.home / folder).mkdir(parents=True, exist_ok=True)
        self.world = FakeWorld(env.home, env.event_queue)
        self.world.start()
        service = env.service
        assert service is not None
        if self.surface == "voice":
            service._speaker_enabled = True
        if self.surface == "telegram":
            service._is_telegram_request = True
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.world is not None:
            self.world.stop()
        self._pipeline.__exit__(exc_type, exc, tb)

    @property
    def service(self):
        return self._pipeline.service

    def seed_file(self, relative: str, content: bytes | str) -> Path:
        assert self.home is not None
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        return path

    def offered_tool_names(self) -> list[str]:
        service = self.service
        assert service is not None
        user = ""
        for msg in reversed(service._messages):
            if msg.get("role") == "user":
                user = str(msg.get("content") or "")
                break
        schemas = service._tools_list_for_message(user) or []
        names = []
        for schema in schemas:
            fn = schema.get("function") if isinstance(schema, dict) else None
            if isinstance(fn, dict) and fn.get("name"):
                names.append(str(fn["name"]))
        return names

    def run_turn(self, user_request: str) -> TurnOutcome:
        assert self.world is not None and self.service is not None
        before = self.world.snapshot_files()
        self.service._messages.append({"role": "user", "content": user_request})
        offered = self.offered_tool_names()
        started = time.monotonic()
        try:
            asyncio.run(asyncio.wait_for(self.service._generate_response(), timeout=self.timeout_s))
        except asyncio.TimeoutError as exc:
            elapsed = time.monotonic() - started
            raise TimeoutError(f"everyday turn exceeded {self.timeout_s}s") from exc
        self._wait_for_image_jobs()
        elapsed = time.monotonic() - started
        after = self.world.snapshot_files()
        self.world.record_filesystem_delta(before, after)
        tool_results = [msg for msg in self.service._messages if msg.get("role") == "tool"]
        reply = ""
        for msg in reversed(self.service._messages):
            if msg.get("role") == "assistant" and msg.get("content"):
                reply = str(msg.get("content") or "")
                break
        events = self._pipeline.drain_events()
        streamed = "".join(
            str(payload.get("token") or "")
            for name, payload in events
            if name == "chat_stream_token" and isinstance(payload, dict)
        )
        if streamed.strip():
            reply = streamed
        return TurnOutcome(
            reply=reply,
            tool_results=tool_results,
            events=events,
            world=self.world,
            elapsed_s=elapsed,
            offered_tools=offered,
            files_before=before,
            files_after=after,
        )

    def check(
        self,
        outcome: TurnOutcome,
        user_request: str,
        *,
        capability: str,
        mode: str,
        allowed: Sequence[str] | None = None,
        expect_failure: bool = False,
        requested_artifact: str = "",
        requested_recipient: str = "",
        requested_count: int | None = None,
        expect_partial_count: int | None = None,
    ) -> None:
        record_coverage(capability, mode, self.surface)
        allowed_caps = list(allowed or (capability,))
        # Telegram turns also deliver the assistant reply on the same channel.
        if self.surface == "telegram" and "telegram_text" not in allowed_caps:
            allowed_caps.append("telegram_text")
        check_invariants(
            TurnEvidence(
                user_request=user_request,
                reply=outcome.reply,
                tool_results=outcome.tool_results,
                world=outcome.world,
                elapsed_s=outcome.elapsed_s,
                timeout_s=self.timeout_s,
                allowed_capabilities=tuple(allowed_caps),
                expect_failure=expect_failure,
                expect_partial_count=expect_partial_count,
                requested_artifact=requested_artifact,
                requested_recipient=requested_recipient,
                requested_count=requested_count,
            )
        )

    def _wait_for_image_jobs(self) -> None:
        try:
            from distr.core.agent.job_queue import get_agent_job_queue

            queue = get_agent_job_queue()
        except Exception:
            return
        deadline = time.monotonic() + min(4.0, self.timeout_s)
        while time.monotonic() < deadline:
            jobs = queue.snapshot(limit=20)
            pending = [
                job
                for job in jobs
                if job.get("kind") == "image" and job.get("status") in {"queued", "running"}
            ]
            if not pending:
                return
            time.sleep(0.05)
