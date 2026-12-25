---
version: alpha
name: Heritage Dark
description: Design tokens captured from tests/fixtures/design/site-b.html.
colors:
  color-1: '#0b1020'
  color-2: '#e6edf7'
  color-3: '#3b82f6'
  color-4: '#131a2e'
  color-5: '#223055'
  color-6: '#ffffff'
typography:
  body:
    fontFamily: JetBrains Mono
    fontSize: 14px
  heading:
    fontFamily: JetBrains Mono
    fontSize: 28px
  mono:
    fontFamily: monospace
    fontSize: 14px
rounded:
  sm: 12px
  md: 6px
spacing:
  s1: 32px
  s2: 16px
  s3: 20px
  s4: 8px
motion:
  fast:
    duration: 150ms
    timingFunction: ease-out
studio: {}
components:
  primary-action:
    backgroundColor: '{colors.color-1}'
    textColor: '#ffffff'
    rounded: '{rounded.sm}'
    padding: 32px
---

## Overview

Design system captured from tests/fixtures/design/site-b.html. Tokens were extracted from CSS custom properties and computed colour/typography values; prose below explains how to apply them.

## Colors

The palette below is the complete allowed set for this design. Components reference tokens by name; do not
hardcode one-off colours outside this list.

## Typography

Two families carry the hierarchy: `JetBrains Mono` for UI text and `monospace` for code/metadata.
Keep sizes on the scale above and avoid introducing new font families without updating this file.

## Layout

Spacing follows the scale above. Use the existing tokens for padding and gaps instead of raw pixel values.

## Shapes

Rounded corners use the `rounded` tokens. Prefer the smallest token that fits the surface.

## Motion & Micro-interaction

Micro-interactions use the `fast` timing token. Avoid bespoke durations; if a new one is needed, add it here.

## Voice & Content Strategy

Labels are short, factual, and sentence case. Errors state what happened and what to do next; no marketing tone.

## Components

Components reference tokens with `{group.token}` syntax. Adding a component means adding its token mapping here.

## Do's and Don'ts

- Do reuse tokens from this file; do not introduce colours or spacing outside it.
- Do keep `:focus-visible` outlines visible.
- Don't use raw hex values in component code when a token exists.
