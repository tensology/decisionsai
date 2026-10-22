---
name: decisions-design-aesthetics
description: Pick a design aesthetic from awesome-design-skills — bundled minimal/professional/enterprise/shadcn/bento; full catalog in reference for on-demand load.
---

<!-- GLOBAL_UI_UX_REFERENCE -->
## Global interface source

Before using this skill for interface work, read the current global `ui-ux-system` skill (`~/.agents/skills/ui-ux-system/SKILL.md`), especially its the owner's rules, settled taste rules, and Definition of Done - UI. Those rules are authoritative and override conflicting guidance here. Aesthetic recipes are opt-in: use them only when the brief explicitly calls for them and they earn their place. This skill adds only its specialized guidance.

# Design Aesthetics (awesome-design-skills)

## Bundled in harness (tokens + SKILL.md)

| Skill | When |
|-------|------|
| **minimal** | Calm SaaS, docs, focused tools |
| **enterprise** | Dense data surfaces |
| **professional** | General product UI |
| **shadcn** | shadcn/ui-aligned components |
| **bento** | Marketing bento grids |

Read the skill's `DESIGN.md` in the same folder for color/type/spacing tokens.

## Full catalog (on demand)

Index: `plugins/community-skills-pack/design-aesthetics-index.json`  
Reference: `../reference/awesome-design-skills/skills/<slug>/`

Load one aesthetic when the user names a vibe (neon, editorial, glassmorphism, etc.):

```text
Read ../reference/awesome-design-skills/skills/neon/SKILL.md and DESIGN.md
```

## vs other design skills

| Layer | Skill |
|-------|--------|
| Real product references | decisions-design-references (Refero, Mobbin, Aceternity) |
| Direction before code | decisions-ui-ideation, frontend-design-direction |
| Aesthetic tokens | this index + bundled aesthetics |
| Implementation | frontend-design, ponytail |

Pick **one** aesthetic skill + **one** reference source — do not stack 50 aesthetics.
