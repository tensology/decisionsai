---
name: recipe-visual-diff-attach
description: >-
  Generate a visual contract diff between before/after snapshots and attach it to a ticket. Use when verifying UI changes or reviewing design drift. Skip when no before snapshot exists.
metadata:
  tier: recipe
  category: recipes
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Recipe Visual Diff Attach

## Overview

Generate a visual contract diff between before/after snapshots and attach it to a ticket. Use when verifying UI changes or reviewing design drift.

## When to Use

- verifying UI changes or reviewing design drift.
- Skip when the description's skip condition applies.

## Process

1. Run `python -m distr.core.design.cli visual-diff before after --label <name> --out <dir>`.
2. Check added colours/tokens against DESIGN.md.
3. Attach with attach_visual_diff(ticket_id, report_path).
4. Mention similarity and remaining differences in the completion note.

## Red Flags

- Skipping verification and declaring the workflow done.
- Reusing stale context instead of re-reading the referenced artifacts.
- Performing irreversible steps without the proper approval/token.

## Verification

- Every process step produced a named artifact or observed result.
- The completion note lists what changed, what was verified, and what was skipped.
