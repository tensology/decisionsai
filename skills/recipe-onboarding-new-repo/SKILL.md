---
name: recipe-onboarding-new-repo
description: >-
  Onboard a new or unfamiliar repository: graph index, context index, docs, test baseline and conventions. Use when starting work in a new repo. Skip if the repo is already understood.
metadata:
  tier: recipe
  category: recipes
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Recipe Onboarding New Repo

## Overview

Onboard a new or unfamiliar repository: graph index, context index, docs, test baseline and conventions. Use when starting work in a new repo.

## When to Use

- starting work in a new repo.
- Skip when the description's skip condition applies.

## Process

1. Index the workspace with the shared code graph and map key symbols.
2. Read README/docs and run the test baseline.
3. Write/refresh the context index and note conventions.
4. Record the first-task plan with blast radius.

## Red Flags

- Skipping verification and declaring the workflow done.
- Reusing stale context instead of re-reading the referenced artifacts.
- Performing irreversible steps without the proper approval/token.

## Verification

- Every process step produced a named artifact or observed result.
- The completion note lists what changed, what was verified, and what was skipped.
