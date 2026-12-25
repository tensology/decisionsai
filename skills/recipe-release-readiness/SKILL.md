---
name: recipe-release-readiness
description: >-
  Pre-release checklist: tests, evidence, rollback, approvals and monitoring window. Use when preparing a release or ship gate. Skip for non-shipping work.
metadata:
  tier: recipe
  category: recipes
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Recipe Release Readiness

## Overview

Pre-release checklist: tests, evidence, rollback, approvals and monitoring window. Use when preparing a release or ship gate.

## When to Use

- preparing a release or ship gate.
- Skip when the description's skip condition applies.

## Process

1. Run tests and paste the observed summary line.
2. Confirm irreversible steps have checksum-bound approval (propose-and-confirm).
3. Name the rollback path (revert-by-track) and monitoring window.
4. Record skipped checks explicitly in the completion note.

## Red Flags

- Skipping verification and declaring the workflow done.
- Reusing stale context instead of re-reading the referenced artifacts.
- Performing irreversible steps without the proper approval/token.

## Verification

- Every process step produced a named artifact or observed result.
- The completion note lists what changed, what was verified, and what was skipped.
