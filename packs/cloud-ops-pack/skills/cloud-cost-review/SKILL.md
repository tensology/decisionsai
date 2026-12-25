---
name: cloud-cost-review
description: >-
  Use when reviewing Google Cloud spend and cost optimization opportunities across projects. Skip for non-cloud billing questions.
metadata:
  tier: atomic
  category: cloud
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Cloud Cost Review

## Overview

Use when reviewing Google Cloud spend and cost optimization opportunities across projects.

## When to Use

- Use when: reviewing Google Cloud spend and cost optimization opportunities across projects.
- Skip when the description's skip condition applies.

## Process

1. Confirm the request matches the trigger; skip otherwise.
2. Execute the cloud workflow and record every artifact.
3. Verify the result and list what was checked.

## Red Flags

- Applying this skill to unrelated requests.
- Declaring completion without verification.

## Verification

- The outcome is verified and the completion note lists what was checked.
