---
name: recipe-skill-audit
description: >-
  Audit skills for trigger accuracy and false fires, and review untested ECC skills. Use when the skill catalog or routing feels noisy. Skip for one-off tasks.
metadata:
  tier: recipe
  category: recipes
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Recipe Skill Audit

## Overview

Audit skills for trigger accuracy and false fires, and review untested ECC skills. Use when the skill catalog or routing feels noisy.

## When to Use

- the skill catalog or routing feels noisy.
- Skip when the description's skip condition applies.

## Process

1. Run scripts/skills_eval.py and the ECC skill audit.
2. For failing skills fix the description trigger/skip wording or mark proficiency.
3. Promote only skills with measured fire accuracy and low false-fire rate.
4. Record before/after accuracy in the evidence report.

## Red Flags

- Skipping verification and declaring the workflow done.
- Reusing stale context instead of re-reading the referenced artifacts.
- Performing irreversible steps without the proper approval/token.

## Verification

- Every process step produced a named artifact or observed result.
- The completion note lists what changed, what was verified, and what was skipped.
