---
name: decisions-visual-diff
description: >-
  Compare two HTML/CSS snapshots (before/after) and attach the visual contract
  diff report to a ticket. Use when verifying that an implementation matches the
  captured design or when reviewing a UI change. Skip when there is no before
  snapshot to compare against.
metadata:
  tier: atomic
  category: design
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_explore
---

# Visual Diff

## Overview

`visual_diff(before_html, after_html, label=..., out_dir=...)` produces a deterministic
report: token changes, added/removed colours, selector changes and a similarity score. The
report is markdown + JSON; `attach_visual_diff(ticket_id, report_path)` records it on the ticket
and appends a trust receipt.

## When to Use

- Use after implementing a captured design to prove how close the result is.
- Use in review to see what a UI change altered structurally.
- Skip when no before snapshot exists.

## Process

1. Run `python -m distr.core.design.cli visual-diff before.html after.html --label <name> --out <dir>`.
2. Read the report: unexplained colour or token changes are findings, not noise.
3. Attach: `attach_visual_diff(ticket_id, report_path)` (writes an attachment record + receipt).
4. Mention the similarity and remaining differences in the completion note.

## Red Flags

- Ignoring `colours_added` — each added colour must exist in DESIGN.md or be removed.
- Treating a high similarity score as proof of correctness; check the selector changes.
- Forgetting to attach the report to the ticket.

## Verification

- `visual_diff_<label>.md` and `.json` exist; the attachment record is on the ticket.
- Every added colour exists in DESIGN.md or is fixed.
