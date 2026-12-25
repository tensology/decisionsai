---
name: recipe-eval-triage
description: >-
  Triage failing evals or nightly reports into fixes or new eval cases. Use when the nightly suite or CI gates fail. Skip for unrelated test flakes.
metadata:
  tier: recipe
  category: recipes
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Recipe Eval Triage

## Overview

Triage failing evals or nightly reports into fixes or new eval cases. Use when the nightly suite or CI gates fail.

## When to Use

- the nightly suite or CI gates fail.
- Skip when the description's skip condition applies.

## Process

1. Read the failing eval id, failure message and trace.
2. Fix the underlying behaviour; do not weaken the assertion.
3. If the failure exposed a missing guard, add a mutation test.
4. Re-run nightly and record before/after.

## Red Flags

- Skipping verification and declaring the workflow done.
- Reusing stale context instead of re-reading the referenced artifacts.
- Performing irreversible steps without the proper approval/token.

## Verification

- Every process step produced a named artifact or observed result.
- The completion note lists what changed, what was verified, and what was skipped.
