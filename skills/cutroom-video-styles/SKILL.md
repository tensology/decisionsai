---
name: cutroom-video-styles
description: Art direction, Blender 3D lighting/world presets, retention hooks, dual-aspect safe zones, and 132 visual style blueprints adapted from doorlessai/explainer-video for DecisionsAI Cutroom (HyperFrames, Blender 3D layers, Blender previz, and shot pipelines). Use when building or styling Cutroom videos, adding new Cutroom HyperFrame or 3D templates, or designing Blender lighting, camera blocking, and visual styles.
---

# Cutroom Video Styles & Blender Art Direction

Use this skill when designing visual styles, building Blender 3D scenes/overlays, authoring Cutroom HyperFrame templates, or directing retention-first video pacing inside DecisionsAI Cutroom.

Adapted from `doorlessai/explainer-video` (132 deterministic style templates, physical-world lighting presets, and QA rules), stripped of third-party promotional hooks and mapped directly onto Cutroom's architecture. If the optional reference clone is present beside the DecisionsAI repo at `../references/explainer-video`, you can inspect any full `STYLE.md` or `demo/index.html` there.

## How This Maps to Cutroom

| Cutroom Surface | Code Location | What to Pull From This Skill |
| --- | --- | --- |
| **Blender 3D Overlays** | `distr/core/planning/blender_3d_layer.py`, `blender_previz_runner.py` | 6 lighting/world presets (`gallery-daylight`, `stratosphere-noon`, `desert-monument`, `sunlit-concrete`, `sunset-ocean`, `noir-maquette`), motivated camera moves, physical materials |
| **Blender Shot Pipeline & Previz** | `distr/core/planning/blender_previz.py`, `blender_shot_pipeline.py` | Beat-by-beat camera blocking, earned holds, 0-3.5s physical paradox hooks, style blueprints from `references/explainer-video/styles/<slug>/STYLE.md` |
| **Cutroom HyperFrame Templates** | `distr/core/planning/cutroom_3d_templates.py` | Dual-aspect `16:9` / `9:16` safe zones, type budget (1 monumental phrase + 1 short line), progressive visual build, 8 concept-to-visual structures |
| **Cutroom Director & QA** | `distr/core/planning/cutroom_director.py`, `video_director.py` | Readcheck QA thresholds (edge clearance >= 14px, text overlap <= 32%, non-blank/non-static checks), sound/Foley pacing map |
| **Audio & Mastering** | `distr/core/planning/cutroom_audio.py`, `final_render.py` | 14 Foley cue archetypes, 6 underscore moods, `-9 dB` speech ducking, `-14 LUFS` / `-1.5 dBTP` loudness target |

## Quick Workflow

1. **Pick a visual direction first** (never default to generic dark-blue rounded rectangles):
   - Read [references/director-playbook.md](references/director-playbook.md) for the Physical-World Manifesto (physical consequence over dashboard cards, two-second no-text test, type budget, 5 golden rules).
   - For Blender lighting and 3D style families, read [references/blender-lighting-and-3d-styles.md](references/blender-lighting-and-3d-styles.md).
2. **Pull a concrete style blueprint from the 132-template catalog** when building a new Cutroom template or Blender look:
   - If the reference clone is present at `../references/explainer-video`:
     - Full catalog index: `../references/explainer-video/skills/explainer-video/references/style-catalog.md`
     - Per-style camera/timing/palette spec: `../references/explainer-video/styles/<slug>/STYLE.md`
     - Reference Three.js/Canvas implementation: `../references/explainer-video/styles/<slug>/demo/index.html`
   - Note: `explainer-video` demos use `window.seekTo(t)`; when porting a template into Cutroom HyperFrames, adapt it to Cutroom's `window.__timelines` contract (see `distr/core/planning/cutroom_3d_templates.py`).
3. **Structure hooks, pacing, and layout safety**:
   - Read [references/retention-hooks-and-qa.md](references/retention-hooks-and-qa.md) for the 5 opening 3-second hook formulas, 8 concept-to-visual mappings, `16:9` / `9:16` safe zones, and automated visual QA gates.
4. **Keep Cutroom conventions intact**:
   - For storyboard edits in Cutroom chat, keep using `patch_cutroom_layers` (never rewrite whole wireframes).
   - For audio transcription/alignment, keep using Cutroom's local ONNX Parakeet/Whisper pipeline (`cutroom_audio.py`).
   - Ignore any external promotional/affiliate links (e.g., Renoise AI, OpenSpeaker) present in the raw upstream `references/explainer-video` repo.
