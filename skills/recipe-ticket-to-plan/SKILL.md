---
name: recipe-ticket-to-plan
description: >-
  Turn a ticket into a step-by-step plan with verifiable tasks. Use when a ticket needs an implementation plan before coding. Skip when a plan already exists.
metadata:
  tier: recipe
  category: recipes
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Recipe Ticket To Plan

## Overview

Turn a ticket into a step-by-step plan with verifiable tasks. Use when a ticket needs an implementation plan before coding.

## When to Use

- a ticket needs an implementation plan before coding.
- Skip when the description's skip condition applies.

## Process

1. Read the ticket acceptance criteria and call decisions_explore on the primary symbol.
2. Break the work into small tasks with one commit each and a verification command per task.
3. Flag irreversible steps that need explicit approval and stop on ambiguity.
4. Write the plan to the ticket/card before implementation starts.

## Red Flags

- Skipping verification and declaring the workflow done.
- Reusing stale context instead of re-reading the referenced artifacts.
- Performing irreversible steps without the proper approval/token.

## Verification

- Every process step produced a named artifact or observed result.
- The completion note lists what changed, what was verified, and what was skipped.
