---
name: recipe-weekly-digest
description: >-
  Produce a weekly digest of shipped work, open blockers and drift items. Use for status summaries or team updates. Skip for real-time incident updates.
metadata:
  tier: recipe
  category: recipes
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Recipe Weekly Digest

## Overview

Produce a weekly digest of shipped work, open blockers and drift items. Use for status summaries or team updates.

## When to Use

- Use for the workflow this recipe names.
- Skip when the description's skip condition applies.

## Process

1. Gather completed cards/commits, open blockers and unresolved drift items.
2. Group by outcome, not by activity; include evidence links.
3. Call out decisions needed from the owner.
4. Keep it skimmable and link sources.

## Red Flags

- Skipping verification and declaring the workflow done.
- Reusing stale context instead of re-reading the referenced artifacts.
- Performing irreversible steps without the proper approval/token.

## Verification

- Every process step produced a named artifact or observed result.
- The completion note lists what changed, what was verified, and what was skipped.
