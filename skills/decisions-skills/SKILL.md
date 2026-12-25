---
name: decisions-skills
description: >-
  Always-on router for the DecisionsAI skill catalog. Use at the start of any task
  to select at most three skills instead of preloading the whole catalog. Skip for
  pure conversation, greetings, or when the user explicitly named the skill to use.
metadata:
  tier: hub
  category: harness
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills decisions_retrieve_instructions
---

# DecisionsAI Skill Router

## Overview

The cabinet holds ~900 skills. The router selects at most three per task. Loading the whole
catalog wastes context and invites false fires; the router turns "what skills exist?" into
"which three skills earn their place on this task?".

## When to Use

- Use at the start of a non-trivial task, ticket, or board card.
- Use when the task mentions a Google product, a framework, a workflow verb, or a domain you
  are unsure the catalog covers.
- Skip for greetings, acknowledgements, or when the user named the exact skill.

## Process

1. Call `decisions_route_skills` with the task text (plus the project stack if known).
2. Accept the top hit only if its description's trigger matches the task; otherwise read the
   second/third hit, or proceed with the built-in workflow and say no skill matched.
3. Load **at most 3** skill bodies; read only the section you will act on.
4. If you need a tool-group contract instead of a full skill, call
   `decisions_retrieve_instructions(group)` — it returns a ≤12-line operating contract.
5. Record which skills were used in the completion note so routing accuracy stays measurable.

## Red Flags

- Loading every skill "just in case" — that is the failure this router exists to prevent.
- Treating a keyword overlap as a trigger match without checking the skill's skip condition.
- Picking an imported skill whose `proficiency` is untested when a native skill fits.

## Verification

- ≤ 3 skills selected per task.
- Every selected skill's trigger condition matches the task text.
- If no skill matched, the completion note says so explicitly.
