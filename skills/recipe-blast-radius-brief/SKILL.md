---
name: recipe-blast-radius-brief
description: >-
  Write a short blast-radius brief for a planned change from the code graph. Use before touching shared code or symbols with many callers. Skip for isolated new files.
metadata:
  tier: recipe
  category: recipes
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Recipe Blast Radius Brief

## Overview

Write a short blast-radius brief for a planned change from the code graph. Use before touching shared code or symbols with many callers.

## When to Use

- Use for the workflow this recipe names.
- Skip when the description's skip condition applies.

## Process

1. Run decisions_blast_radius (or read it from decisions_explore).
2. List affected files/symbols, importers and dynamic-dispatch files.
3. Name the tests that must run and the rollback unit (track/card).
4. Attach the brief to the ticket plan.

## Red Flags

- Skipping verification and declaring the workflow done.
- Reusing stale context instead of re-reading the referenced artifacts.
- Performing irreversible steps without the proper approval/token.

## Verification

- Every process step produced a named artifact or observed result.
- The completion note lists what changed, what was verified, and what was skipped.
