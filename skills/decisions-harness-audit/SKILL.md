---
name: decisions-harness-audit
description: Use when auditing DecisionsAI, Codex, Claude, Cursor, Gemini, Pi, Cline, RTK, workflow pre_chain skills, hooks, projected commands, skill routing, or harness setup for drift, duplication, dead references, slow hooks, bloated context, or stale config.
---

# Decisions Harness Audit

Use this for read-only harness health checks. It audits what is actually installed and projected, then produces verified findings with benchmark commands.

## Workflow

1. **Map the surface**: Decisions bundled skills, registry rows, workflow `pre_chain` usage, projected project skills, local agent configs, RTK, and available CLI backends.
2. **Inventory by domain**: hooks/config, instruction surface, skill registry, projected commands, workflow chains, session/history friction, state files, compaction-limit (`SKILL.md >= 20,000 B`), leaked dev/test files, and secrets exposure.
3. **Adversarial refuter pass**: For each candidate finding, run an explicit refutation check against disk (re-read the exact file, verify path existence, check whether the guardrail is already enforced elsewhere, and test whether the issue is already resolved). Drop refuted findings and record the refute count.
4. **Benchmark baseline**: Capture runnable metrics so fixes are provable, not self-attested:
   - `skills doctor --json` error count (including compaction-limit and leaked-dev-files)
   - Instruction surface total byte budget
   - Hook health and startup latency (ms)
   - Dead-reference count
5. **Synthesize**: Write surviving findings as `delete` / `update` / `enhance` / `new` recommendations with disk evidence, confidence, effort, and exact before/after benchmark commands.
6. For Decisions workflows, return artifact paths and a PASS/MISS/SKIP summary. Do not apply fixes.

## Red Flags

- Reporting first-pass findings without an adversarial refuter pass on disk (first-pass audits typically carry ~30% false positives).
- Recommending deletion of a skill or hook without verifying callers across `.decisions/`, `scripts/`, and projected harness folders.
- Claiming an optimization worked without re-running the runnable benchmark suite.

## Verification

- Every reported finding cites an exact file path and line/byte measurement verified during the refuter pass.
- `python scripts/decisions_cli.py skills doctor --json` runs cleanly and its counts match the report.
- Zero files were modified (read-only guarantee verified via `git status --porcelain`).

## References

- Read `references/harness-adapters.md` for harness-specific paths and command equivalents.
- Use `scripts/harness_inventory.py` for a deterministic first-pass inventory.

## Rules

- This skill is read-only.
- Do not remove, rewrite, or move files.
- Do not recommend loosening permissions as an optimization.
- Treat duplicate skills as merge candidates only when the local Decisions skill is not already canonical.
- AgentManager is reference material only; do not suggest replacing DecisionsAI board orchestration with it.
