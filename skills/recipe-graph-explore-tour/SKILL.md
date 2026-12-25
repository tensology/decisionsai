---
name: recipe-graph-explore-tour
description: >-
  Answer a codebase question in one graph call: source, call paths, blast radius. Use when exploring unfamiliar code in an indexed repo. Skip when the repo has no .decisions/graph.json.
metadata:
  tier: recipe
  category: recipes
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Recipe Graph Explore Tour

## Overview

Answer a codebase question in one graph call: source, call paths, blast radius. Use when exploring unfamiliar code in an indexed repo.

## When to Use

- exploring unfamiliar code in an indexed repo.
- Skip when the description's skip condition applies.

## Process

1. Call decisions_explore once with the question or exact symbol names.
2. Treat the returned numbered source as already read.
3. Use decisions_node for details and decisions_blast_radius before edits.
4. Say which graph calls answered the task.

## Red Flags

- Skipping verification and declaring the workflow done.
- Reusing stale context instead of re-reading the referenced artifacts.
- Performing irreversible steps without the proper approval/token.

## Verification

- Every process step produced a named artifact or observed result.
- The completion note lists what changed, what was verified, and what was skipped.
