---
name: decisions-drift-report
description: >-
  Check for drift between documentation and code: compare specs, DESIGN.md,
  ticket markdown and kanban cards against the live workspace and shared code
  graph, emit YYYY-MM-DD_DRIFT_REPORT.md and open one remediation card per
  unresolved difference. Use when asked whether docs/specs/tickets are stale,
  out of sync with the code, or need a drift report. Skip when the repository
  has no docs/specs/tickets, or for pure code-review tasks with no document.
metadata:
  tier: hub
  category: drift
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_explore
---

# DecisionsAI Drift Report

## Overview

Docs rot silently. `decisions drift <dir>` scans markdown documents, DESIGN.md,
`.tickets/` and kanban cards against the workspace and the shared code graph, and
writes a dated `YYYY-MM-DD_DRIFT_REPORT.md` with one row per unresolved difference.
Each difference is then a user decision: update the document or fix the code.

## When to Use

- Use when a spec, DESIGN.md or ticket may be out of date with the code.
- Use before a release or handoff to check docs/tickets still describe reality.
- Skip for pure code review with no referenced document, or repos with no docs.

## Process

1. Run `python -m distr.core.workflow.drift <dir>` (optionally `--cards cards.json`,
   `--create-cards` to open remediation cards, `--json` for machine output).
2. Read the emitted `YYYY-MM-DD_DRIFT_REPORT.md` row by row.
3. For each drift item, choose **update the document** or **fix the code**; do not
   silently ignore a missing_symbol_reference or stale_line_reference.
4. Report the counts by kind and the report path in the completion note.

## Red Flags

- Editing code to satisfy a stale document without checking which one is correct.
- Ignoring `missing_symbol_reference` because the symbol "probably got renamed".
- Regenerating the report and declaring victory without resolving items.
- Running drift on an unindexed workspace and trusting symbol checks (the report
  says `code graph: not indexed`).

## Verification

- The report file exists with the current date and lists every drift item with
  source, line/location and remediation.
- Each item is either fixed in the document or has a remediation card.
- Re-running drift reports 0 items for resolved drift.
