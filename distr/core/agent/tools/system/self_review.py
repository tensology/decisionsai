"""Agent tool: run the debug-mode self-review ("review yourself").

Hard-gated on developer debug mode. Produces the dated Markdown + JSONL review and
mirrors the top findings as advice proposals; it never edits code.
"""

from __future__ import annotations

from typing import Any

from langchain.tools import BaseTool
from pydantic import BaseModel, Field


class SelfReviewInput(BaseModel):
    dry_run: bool = Field(
        default=False,
        description="Preview only: write the review files and rank ideas, but send no Telegram or Incoming proposal.",
    )


class SelfReviewTool(BaseTool):
    name: str = "self_review"
    description: str = (
        "Review yourself: when the user says 'review yourself', 'run a self-review' or asks how you can improve, "
        "read the previous day's logs, sessions, lane changes, thread timers, proposals, Telegram/desktop "
        "interactions and job-progress deliveries, detect mistakes (wrong/fallback dispatch, skipped approval gate, "
        "stalls, repeated asks, model downgrades, errors and more), and write a dated report with ranked value ideas. "
        "The top findings are filed as advice proposals in Telegram and Incoming; nothing is ever changed in code. "
        "Available only in developer debug mode."
    )
    args_schema: type[BaseModel] = SelfReviewInput

    def _run(self, dry_run: bool = False, **kwargs: Any) -> str:
        from distr.core.mempalace.selfimprove import config, review

        if not config.review_enabled():
            return ("Self-review is available only in developer debug mode (DEBUG=True). "
                    "Turn on debug mode to run it.")
        out = review.run(dry_run=bool(dry_run))
        if out.get("skipped"):
            return f"Self-review skipped: {out['skipped']}."
        top = out.get("findings", 0)
        ideas = out.get("ideas") or []
        head = (f"Self-review for {out['day']}: {top} finding(s), {len(ideas)} ranked idea(s). "
                f"Report: {out['md']} (JSONL: {out['jsonl']}).")
        ranked = " ".join(f"{i['rank']}. {i['idea']}" for i in ideas[:3])
        mirrored = sum(1 for p in out.get("proposals", []) if p.get("mirrored"))
        tail = f" Mirrored {mirrored} advice proposal(s) to Telegram and Incoming; nothing was changed."
        return (head + (" " + ranked if ranked else "") + tail).strip()
