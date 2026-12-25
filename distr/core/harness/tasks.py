"""Benchmark task seeds for the deterministic harness-recursion adapter (no live model)."""

from __future__ import annotations

from .recursion import Task  # noqa: F401  (type reuse)


def routing_tasks() -> list:
    from .recursion import Task

    return [
        Task(task_id="noisy-bigquery", domain="data-query",
             prompt="Query a BigQery datashet table", expected_any=["bigquery-basics"]),
        Task(task_id="noisy-code-review", domain="code-review",
             prompt="Revew this pull requst before I marge it", expected_any=["code-review-and-quality"]),
        Task(task_id="noisy-email", domain="email-ops",
             prompt="Send an emal with Gmal", expected_any=["gws-gmail-send"]),
    ]
