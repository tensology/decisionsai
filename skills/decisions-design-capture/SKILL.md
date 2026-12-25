---
name: decisions-design-capture
description: >-
  Capture a design system from a live URL, local HTML file or screenshot and run
  the full chain: extract HTML → extract DESIGN.md → implement in our stack →
  visual diff. Use when asked to match an existing site's look, turn a page into
  a DESIGN.md contract, or verify a UI change against its source design. Skip
  when the work is a token-level tweak to an existing DESIGN.md (edit it directly).
metadata:
  tier: hub
  category: design
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_explore
---

# DecisionsAI Design Capture

## Overview

The chain turns a real page into an enforceable design contract:
`extract-html` → `extract-design-md` → `implement` → `visual-diff`. Each step has its own
skill (`decisions-extract-design-md`, `decisions-visual-diff`) and every artifact lands on disk
so the UI gate and reviewers can check it.

## When to Use

- Use when a user points at a site/page and wants our UI to match it.
- Use when a design system exists only as HTML/CSS and needs a `DESIGN.md`.
- Use to verify a UI change against its source design snapshot.
- Skip for small token edits in an existing `design/DESIGN.md`; edit and lint instead.

## Process

1. Capture: `python -m distr.core.design.cli capture <url|file> --out <dir>` — writes the HTML
   snapshot, `DESIGN.md` (lint-clean), `exports/` (Tailwind, CSS vars, DTCG) and validates them.
2. Extract rules: follow `decisions-extract-design-md` to review the generated tokens and prose;
   replace captured names with semantic ones before committing.
3. Implement against the tokens only — never invent a colour outside `DESIGN.md`.
4. Diff: follow `decisions-visual-diff` on the before/after snapshots; attach the report to the
   ticket (`attach_visual_diff`).
5. Gate: UI completion runs `trust.gate.enforce_design_gate`; fix every lint finding it cites.

## Red Flags

- Skipping the visual diff because "only a CSS tweak" — regressions hide there.
- Shipping a captured DESIGN.md without linting it (`contrast_below_aa`, broken references).
- Hardcoding colours from the screenshot instead of adding tokens to DESIGN.md first.
- Attaching a visual diff to nothing: the report must land on the ticket.

## Verification

- `DESIGN.md` lints with 0 errors and exports validate (`node --check` + JSON parse).
- The design gate passes on the changed UI (or every blocking reason is addressed).
- The visual-diff report path is attached to the ticket and mentioned in the completion note.
