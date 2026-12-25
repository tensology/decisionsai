---
name: recipe-review-before-merge
description: >-
  Orchestrate the pre-merge workflow: call the code review skill, run the UI design gate and attach evidence before merging. Use when you want the full merge-readiness checklist executed end to end. Skip when you just want a code review of a diff (use code-review-and-quality directly), or for trivial doc typos.
metadata:
  tier: recipe
  category: recipes
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Recipe Review Before Merge

## Overview

Run a multi-axis review before merging a change: correctness, readability, architecture, security, performance, plus design gate for UI. Use when a diff or PR is ready for review.

## When to Use

- a diff or PR is ready for review.
- Skip when the description's skip condition applies.

## Process

1. Collect the diff and route to code-review-and-quality; cite file:line for every finding.
2. For UI changes run the design gate (no off-contract colours) and attach evidence.
3. Separate defects introduced by this change from older issues in the base.
4. Block on blockers/majors; list what was not verified.

## Red Flags

- Skipping verification and declaring the workflow done.
- Reusing stale context instead of re-reading the referenced artifacts.
- Performing irreversible steps without the proper approval/token.

## Verification

- Every process step produced a named artifact or observed result.
- The completion note lists what changed, what was verified, and what was skipped.
