---
version: alpha
name: Heritage Light
description: Design tokens captured from tests/fixtures/design/site-a.html.
colors:
  color-1: '#1a1c1e'
  color-2: '#f7f5f2'
  color-3: '#b8422e'
  color-4: '#ffffff'
  color-5: '#e5e0d8'
typography:
  body:
    fontFamily: Public Sans
    fontSize: 16px
  heading:
    fontFamily: Public Sans
    fontSize: 40px
  mono:
    fontFamily: monospace
    fontSize: 16px
rounded:
  sm: 8px
  md: 4px
spacing:
  s1: 24px
  s2: 12px
  s3: 16px
  s4: 10px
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
    padding: 24px
---

## Overview

Design system captured from tests/fixtures/design/site-a.html. Tokens were extracted from CSS custom properties and computed colour/typography values; prose below explains how to apply them.

## Colors

The palette below is the complete allowed set for this design. Components reference tokens by name; do not
hardcode one-off colours outside this list.

## Typography

Two families carry the hierarchy: `Public Sans` for UI text and `monospace` for code/metadata.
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
