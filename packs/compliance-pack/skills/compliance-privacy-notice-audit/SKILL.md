---
name: compliance-privacy-notice-audit
description: >-
  Use when auditing a privacy notice against consent, retention and data-subject-rights requirements. Skip for code review only.
metadata:
  tier: atomic
  category: compliance
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Compliance Privacy Notice Audit

## Overview

Use when auditing a privacy notice against consent, retention and data-subject-rights requirements.

## When to Use

- Use when: auditing a privacy notice against consent, retention and data-subject-rights requirements.
- Skip when the description's skip condition applies.

## Process

1. Confirm the request matches the trigger; skip otherwise.
2. Execute the compliance workflow and record every artifact.
3. Verify the result and list what was checked.

## Red Flags

- Applying this skill to unrelated requests.
- Declaring completion without verification.

## Verification

- The outcome is verified and the completion note lists what was checked.
