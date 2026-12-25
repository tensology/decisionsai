---
name: recipe-email-triage-to-cards
description: >-
  Triage Gmail/client emails into kanban cards or replies. Use for inbox triage workflows. Skip for sending marketing email.
metadata:
  tier: recipe
  category: recipes
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Recipe Email Triage To Cards

## Overview

Triage Gmail/client emails into kanban cards or replies. Use for inbox triage workflows.

## When to Use

- Use for the workflow this recipe names.
- Skip when the description's skip condition applies.

## Process

1. Classify each email (bug/request/question/noise) with the client context.
2. Create or link a card with acceptance criteria for actionable bugs.
3. Draft replies for review; send only after explicit confirmation.
4. Archive/label per the triage rule and note what was skipped.

## Red Flags

- Skipping verification and declaring the workflow done.
- Reusing stale context instead of re-reading the referenced artifacts.
- Performing irreversible steps without the proper approval/token.

## Verification

- Every process step produced a named artifact or observed result.
- The completion note lists what changed, what was verified, and what was skipped.
