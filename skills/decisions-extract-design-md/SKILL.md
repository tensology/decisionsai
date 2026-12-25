---
name: decisions-extract-design-md
description: >-
  Turn HTML/CSS or a capture into a DESIGN.md contract: tokens, prose rationale,
  section order and lint hygiene. Use when DESIGN.md files must be created or
  refreshed from a page. Skip when DESIGN.md already exists and only a token
  value needs changing.
metadata:
  tier: atomic
  category: design
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_explore
---

# Extract DESIGN.md

## Overview

`design_md_from_html` (in `distr.core.design.capture`) generates a `DESIGN.md` from HTML/CSS:
studio `--*` variables, colour literals, font families, sizes, radii and spacing, plus a
lint-clean prose skeleton that an agent or human then makes semantic.

## When to Use

- Use when a page or HTML snapshot has no DESIGN.md yet.
- Use to refresh an existing DESIGN.md after a visual redesign.
- Skip when editing an existing token value (edit + `design.cli lint`).

## Process

1. Run `python -m distr.core.design.cli capture <target> --out <dir>` or call
   `design_md_from_html(html, name=..., source_url=...)`.
2. Rename generic token keys to semantic ones; keep every colour/radius/spacing value.
3. Run `python -m distr.core.design.cli lint <dir>/DESIGN.md` — 0 errors required.
4. Run `python -m distr.core.design.cli export <dir>/DESIGN.md --out <dir>/exports` and ensure
   validation passes.
5. If the repo is DecisionsAI itself, also run `check-studio` so `--studio-*` tokens match.

## Red Flags

- Leaving `color-1`, `s1` names in a committed DESIGN.md.
- Copying screenshots' colours without checking WCAG contrast (`contrast_below_aa`).
- Exporting before lint passes (invalid tokens propagate to Tailwind/CSS vars).

## Verification

- `lint` returns 0 errors; `export` validation ok=true.
- `check-studio` returns 0 findings for repos with `design-system.html`.
