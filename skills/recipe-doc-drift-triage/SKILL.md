---
name: recipe-doc-drift-triage
description: >-
  Run a drift report and triage each difference into 'update doc' or 'fix code'. Use when docs/specs may be stale. Skip if no docs exist.
metadata:
  tier: recipe
  category: recipes
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Recipe Doc Drift Triage

## Overview

Run a drift report and triage each difference into 'update doc' or 'fix code'. Use when docs/specs may be stale.

## When to Use

- docs/specs may be stale.
- Skip when the description's skip condition applies.

## Process

1. Run `python -m distr.core.workflow.drift <dir>` and read the dated report.
2. For each item decide update-document vs fix-code; never ignore a missing symbol silently.
3. Open a remediation card per unresolved item.
4. Re-run drift until resolved items disappear.

## Red Flags

- Skipping verification and declaring the workflow done.
- Reusing stale context instead of re-reading the referenced artifacts.
- Performing irreversible steps without the proper approval/token.

## Verification

- Every process step produced a named artifact or observed result.
- The completion note lists what changed, what was verified, and what was skipped.
