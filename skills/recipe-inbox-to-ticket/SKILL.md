---
name: recipe-inbox-to-ticket
description: >-
  Convert one inbox message or form response into a single well-formed ticket. Use when a request arrives outside the board. Skip for bulk import (use batch triage).
metadata:
  tier: recipe
  category: recipes
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Recipe Inbox To Ticket

## Overview

Convert one inbox message or form response into a single well-formed ticket. Use when a request arrives outside the board.

## When to Use

- a request arrives outside the board.
- Skip when the description's skip condition applies.

## Process

1. Extract title, problem, requested outcome and reporter.
2. Add testable acceptance criteria, non-goals and open questions.
3. Run intake_with_graph to attach blast-radius context.
4. Create the ticket and link the source message.

## Red Flags

- Skipping verification and declaring the workflow done.
- Reusing stale context instead of re-reading the referenced artifacts.
- Performing irreversible steps without the proper approval/token.

## Verification

- Every process step produced a named artifact or observed result.
- The completion note lists what changed, what was verified, and what was skipped.
