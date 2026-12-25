---
name: media-audio-loudness-check
description: >-
  Use when checking audio loudness, LUFS loudness targets and clipping before a Cutroom or podcast export. Skip for image-only or silent-video tasks.
metadata:
  tier: atomic
  category: media
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# Media Audio Loudness Check

## Overview

Use when checking audio loudness, LUFS loudness targets and clipping before a Cutroom or podcast export.

## When to Use

- Use when: checking audio loudness, LUFS loudness targets and clipping before a Cutroom or podcast export.
- Skip when the description's skip condition applies.

## Process

1. Confirm the request matches the trigger; skip otherwise.
2. Execute the media workflow and record every artifact.
3. Verify the result and list what was checked.

## Red Flags

- Applying this skill to unrelated requests.
- Declaring completion without verification.

## Verification

- The outcome is verified and the completion note lists what was checked.
