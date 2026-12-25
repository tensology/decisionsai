---
name: recipe-policy-check
description: >-
  Check what the tiered policy allows for a tool call and mode before acting. Use when unsure whether an action needs approval or should be denied. Skip for pure read-only queries.
metadata:
  tier: recipe
  category: recipes
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Recipe Policy Check

## Overview

Check what the tiered policy allows for a tool call and mode before acting. Use when unsure whether an action needs approval or should be denied.

## When to Use

- unsure whether an action needs approval or should be denied.
- Skip when the description's skip condition applies.

## Process

1. Run `python -m distr.core.trust.policy_engine check --tool <name> --mode <mode>`.
2. Read the matched rule, tier and checker hits.
3. In non-interactive contexts expect ask_user to become deny.
4. Respect deny; escalate approval only through the proper flow.

## Red Flags

- Skipping verification and declaring the workflow done.
- Reusing stale context instead of re-reading the referenced artifacts.
- Performing irreversible steps without the proper approval/token.

## Verification

- Every process step produced a named artifact or observed result.
- The completion note lists what changed, what was verified, and what was skipped.
