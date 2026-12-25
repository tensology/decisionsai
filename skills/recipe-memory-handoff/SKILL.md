---
name: recipe-memory-handoff
description: >-
  Write a session handoff: what changed, what was verified, what is open. Use at the end of a work session or before switching harnesses. Skip mid-task.
metadata:
  tier: recipe
  category: recipes
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Recipe Memory Handoff

## Overview

Write a session handoff: what changed, what was verified, what is open. Use at the end of a work session or before switching harnesses.

## When to Use

- Use for the workflow this recipe names.
- Skip when the description's skip condition applies.

## Process

1. Summarize changes with commit hashes and verification commands.
2. List open items, blockers and the next concrete action.
3. Report metrics/evidence paths and any regressions.
4. Update .decisions/memory/handoff.md and MemPalace.

## Red Flags

- Skipping verification and declaring the workflow done.
- Reusing stale context instead of re-reading the referenced artifacts.
- Performing irreversible steps without the proper approval/token.

## Verification

- Every process step produced a named artifact or observed result.
- The completion note lists what changed, what was verified, and what was skipped.
