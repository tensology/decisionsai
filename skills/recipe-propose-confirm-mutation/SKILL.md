---
name: recipe-propose-confirm-mutation
description: >-
  Run a mutation safely through checksum-bound propose-and-confirm. Use for email sends, board cancels, deploy commits or any irreversible action. Skip for read-only calls.
metadata:
  tier: recipe
  category: recipes
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Recipe Propose Confirm Mutation

## Overview

Run a mutation safely through checksum-bound propose-and-confirm. Use for email sends, board cancels, deploy commits or any irreversible action.

## When to Use

- Use for the workflow this recipe names.
- Skip when the description's skip condition applies.

## Process

1. Propose the change (change list + checksum + expiry) and show it to the user.
2. Confirm only with that token; never reuse, never edit args after proposing.
3. Execute, then verify the receipt and audit line.
4. On any token error (expired/replay/tamper) re-propose from scratch.

## Red Flags

- Skipping verification and declaring the workflow done.
- Reusing stale context instead of re-reading the referenced artifacts.
- Performing irreversible steps without the proper approval/token.

## Verification

- Every process step produced a named artifact or observed result.
- The completion note lists what changed, what was verified, and what was skipped.
