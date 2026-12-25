---
name: recipe-plan-to-pr
description: >-
  Execute an approved plan into a pull request with per-task commits and evidence. Use when a plan is approved and ready to build. Skip for exploratory spikes.
metadata:
  tier: recipe
  category: recipes
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Recipe Plan To Pr

## Overview

Execute an approved plan into a pull request with per-task commits and evidence. Use when a plan is approved and ready to build.

## When to Use

- a plan is approved and ready to build.
- Skip when the description's skip condition applies.

## Process

1. Confirm the plan is approved and the baseline is clean.
2. For each task: failing test, minimal code, regression run, build, commit.
3. Stop on failing tests or ambiguous spec instead of pushing through.
4. Open the PR with a summary mapping tasks to commits and evidence.

## Red Flags

- Skipping verification and declaring the workflow done.
- Reusing stale context instead of re-reading the referenced artifacts.
- Performing irreversible steps without the proper approval/token.

## Verification

- Every process step produced a named artifact or observed result.
- The completion note lists what changed, what was verified, and what was skipped.
