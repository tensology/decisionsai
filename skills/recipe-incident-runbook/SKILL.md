---
name: recipe-incident-runbook
description: >-
  Follow a production incident runbook: triage, contain, rollback, communicate. Use during live incidents. Skip for planned maintenance with no impact.
metadata:
  tier: recipe
  category: recipes
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Recipe Incident Runbook

## Overview

Follow a production incident runbook: triage, contain, rollback, communicate. Use during live incidents.

## When to Use

- Use for the workflow this recipe names.
- Skip when the description's skip condition applies.

## Process

1. Classify severity and blast radius; open an incident note.
2. Contain: prefer safe revert-by-track / rollback over forward fixes while unstable.
3. Communicate status with facts and next checkpoint.
4. Close with post-mortem setup and receipts attached.

## Red Flags

- Skipping verification and declaring the workflow done.
- Reusing stale context instead of re-reading the referenced artifacts.
- Performing irreversible steps without the proper approval/token.

## Verification

- Every process step produced a named artifact or observed result.
- The completion note lists what changed, what was verified, and what was skipped.
