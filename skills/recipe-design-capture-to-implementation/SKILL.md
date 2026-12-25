---
name: recipe-design-capture-to-implementation
description: >-
  Take a URL or HTML snapshot to DESIGN.md, implement against its tokens, then gate the result. Use when matching an external design. Skip for token tweaks to an existing DESIGN.md.
metadata:
  tier: recipe
  category: recipes
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Recipe Design Capture To Implementation

## Overview

Take a URL or HTML snapshot to DESIGN.md, implement against its tokens, then gate the result. Use when matching an external design.

## When to Use

- matching an external design.
- Skip when the description's skip condition applies.

## Process

1. Run capture_chain to produce DESIGN.md and validated exports.
2. Rename tokens semantically and lint to 0 errors.
3. Implement using only DESIGN.md tokens; run the design gate on the diff.
4. Attach the visual diff report to the ticket.

## Red Flags

- Skipping verification and declaring the workflow done.
- Reusing stale context instead of re-reading the referenced artifacts.
- Performing irreversible steps without the proper approval/token.

## Verification

- Every process step produced a named artifact or observed result.
- The completion note lists what changed, what was verified, and what was skipped.
