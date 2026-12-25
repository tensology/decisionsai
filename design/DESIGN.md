---
version: alpha
name: DecisionsAI Studio
description: Canonical design tokens for the DecisionsAI desktop app and studio UI,
  mirrored from design-system.html and distr/gui/web/static/development/shell.css.
colors:
  bg: '#0d1642'
  panel: '#1b2140'
  raised: '#202852'
  raised-2: '#28315e'
  line: rgba(255, 255, 255, 0.20)
  line-soft: rgba(255, 255, 255, 0.10)
  text: '#ececf1'
  muted: '#a5acc5'
  dim: '#727b9a'
  accent: '#f97316'
  accent-soft: rgba(249, 115, 22, 0.16)
  accent-light: '#fb923c'
  green: '#22c55e'
  success-text: '#4ade80'
  success-soft: '#16321f'
  amber: '#f59e0b'
  warning-text: '#fbbf24'
  warning-soft: '#3a2c10'
  red: '#ef4444'
  danger-text: '#fca5a5'
  danger-soft: '#3a1d24'
typography:
  body:
    fontFamily: ui-sans-serif, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif
    fontSize: 14px
  heading:
    fontFamily: ui-sans-serif, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif
    fontSize: 24px
  label:
    fontFamily: ui-sans-serif, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif
    fontSize: 12px
  mono:
    fontFamily: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace
    fontSize: 12px
rounded:
  sm: 8px
  md: 12px
  pill: 999px
spacing:
  xs: 4px
  sm: 8px
  md: 12px
  lg: 20px
  xl: 32px
motion:
  fast:
    duration: 150ms
    timingFunction: ease-out
components:
  button-primary:
    backgroundColor: '{colors.accent}'
    textColor: '{colors.bg}'
    rounded: '{rounded.sm}'
    padding: 8px
  button-secondary:
    backgroundColor: '{colors.raised-2}'
    textColor: '{colors.text}'
    rounded: '{rounded.sm}'
    padding: 8px
  button-danger:
    backgroundColor: '{colors.danger-soft}'
    textColor: '{colors.danger-text}'
    rounded: '{rounded.sm}'
    padding: 8px
  input-field:
    backgroundColor: '{colors.bg}'
    textColor: '{colors.text}'
    rounded: '{rounded.sm}'
    padding: 8px
  card-surface:
    backgroundColor: '{colors.raised}'
    textColor: '{colors.text}'
    rounded: '{rounded.md}'
    padding: 14px
  badge-success:
    backgroundColor: '{colors.success-soft}'
    textColor: '{colors.success-text}'
    rounded: '{rounded.pill}'
    padding: 3px
  badge-warning:
    backgroundColor: '{colors.warning-soft}'
    textColor: '{colors.warning-text}'
    rounded: '{rounded.pill}'
    padding: 3px
  badge-danger:
    backgroundColor: '{colors.danger-soft}'
    textColor: '{colors.danger-text}'
    rounded: '{rounded.pill}'
    padding: 3px
studio:
  --studio-accent: '#f97316'
  --studio-accent-light: '#fb923c'
  --studio-accent-soft: rgba(249, 115, 22, 0.16)
  --studio-amber: '#f59e0b'
  --studio-bg: '#0d1642'
  --studio-danger-text: '#fca5a5'
  --studio-dim: '#727b9a'
  --studio-green: '#22c55e'
  --studio-line: rgba(255, 255, 255, 0.20)
  --studio-line-soft: rgba(255, 255, 255, 0.10)
  --studio-mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace
  --studio-muted: '#a5acc5'
  --studio-panel: '#1b2140'
  --studio-radius: 12px
  --studio-raised: '#202852'
  --studio-raised-2: '#28315e'
  --studio-red: '#ef4444'
  --studio-sans: ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif
  --studio-success-text: '#4ade80'
  --studio-text: '#ececf1'
  --studio-warning-text: '#fbbf24'
---

## Overview

DecisionsAI Studio is a dense, operational, dark-surface interface for running agents, boards, and
the desktop co-pilot. It mirrors the canonical `--studio-*` tokens from `design-system.html`; this file
is the contract that agents read before touching UI. Technical Handout: information-first, no decorative
chrome, high signal density, legible contrast.

## Colors

The palette is a deep indigo surface stack (`bg` → `panel` → `raised` → `raised-2`) with one warm accent
(`accent`, #f97316) that is the sole driver for interaction. Status colours are reserved: green/success for
verified, amber/warning for needs review, red/danger for blocked. Soft variants are the only allowed badge
backgrounds; never invent a new hue.

## Typography

UI text uses the system sans stack at 14px body / 12px labels, headings at 24px and bold with tight
tracking. Code, ids and metadata use the mono stack at 12px. Do not add font families outside these tokens.

## Layout

Spacing uses the scale (4 / 8 / 12 / 20 / 32px). Panels use `panel` with 1px `line-soft` borders and 20px
padding; grids use 12px gaps. Keep density crisp and operational; no marketing hero layouts inside the app.

## Elevation & Depth

Depth is expressed through the surface stack, not drop shadows: `bg` is the page floor, `panel` holds
cards and sections, `raised` and `raised-2` lift interactive rows and secondary controls. Hover raises one
step; focus uses a 2px `accent` outline with 2px offset.

## Shapes

Rounded corners use the `rounded` tokens: `sm` (8px) for buttons/inputs/swatches, `md` (12px) for section
panels, `pill` (999px) for badges and meta pills.

## Motion & Micro-interaction

Micro-interactions use the `fast` token (150ms, ease-out) for colour transitions on hover/focus. Do not add
bespoke durations or animating layouts; reduced-motion users get instant state changes.

## Voice & Content Strategy

Labels are short, factual and sentence case. Errors state what happened and what to do next. No exclamation
marks, no marketing adjectives, no anthropomorphic chatter in the UI chrome.

## Components

Components reference tokens with `{group.token}` syntax and are the canonical forms: primary, secondary and
danger buttons; the input field; the raised card surface; and success/warning/danger badges. Adding a
component means adding its token mapping here first.

## Do's and Don'ts

- Do reuse `--studio-*` tokens and this file's tokens; never hardcode one-off hex colours in UI code.
- Do preserve `:focus-visible` outlines and readable contrast on every interactive control.
- Do use status colours only for their meaning; don't use `accent` for destructive actions.
- Don't add new colours, fonts or spacing outside this file; update DESIGN.md first, then export.
- Don't use drop shadows or gradients that are not part of the surface stack.
