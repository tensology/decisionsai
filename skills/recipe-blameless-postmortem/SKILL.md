---
name: recipe-blameless-postmortem
description: >-
  Set up a blameless post-mortem doc with timeline, impact, root cause and action items. Use after incidents or failed releases. Skip for trivial one-line fixes.
metadata:
  tier: recipe
  category: recipes
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Recipe Blameless Postmortem

## Overview

Set up a blameless post-mortem doc with timeline, impact, root cause and action items. Use after incidents or failed releases.

## When to Use

- Use for the workflow this recipe names.
- Skip when the description's skip condition applies.

## Process

1. Capture timeline with timestamps and evidence links.
2. State impact, detection path and root cause (not blame).
3. Create action items with owners and tickets.
4. Link the rollback/revert track and receipts.

## Red Flags

- Skipping verification and declaring the workflow done.
- Reusing stale context instead of re-reading the referenced artifacts.
- Performing irreversible steps without the proper approval/token.

## Verification

- Every process step produced a named artifact or observed result.
- The completion note lists what changed, what was verified, and what was skipped.
