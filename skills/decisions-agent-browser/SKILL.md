---
name: decisions-agent-browser
description: Low-token headless browser automation via Vercel's agent-browser CLI (accessibility-tree snapshots instead of screenshot loops). Use inside DecisionsAI for routine web navigation, UI inspection, form flows, and data extraction where Playwright screenshots waste context tokens.
---

# DecisionsAI Agent-Browser Skill

`agent-browser` (`/opt/homebrew/bin/agent-browser`, verified `v0.33.2`) drives a headless browser using **compact accessibility-tree snapshots with `@eN` element refs** instead of full-page screenshots and heavy MCP tool schemas (~15x fewer tokens per page interaction).

## When to Use
- **Use `agent-browser`** for routine web navigation, reading JS-rendered pages, inspecting DOM/a11y structure, clicking/filling forms, and fast UI checks — especially when running local models with tighter context windows.
- **Fall back to Playwright / visual browser QA** when you specifically need pixel-level visual inspection (layout, alignment, contrast, screenshots) or complex multi-tab authenticated workflows.

## Core Loop
```bash
# 1. Open target URL
agent-browser open "http://127.0.0.1:8000"

# 2. Capture interactive accessibility tree (compact @e1, @e2... refs)
agent-browser snapshot -i

# 3. Interact using refs (no fragile CSS selectors)
agent-browser click @e4
agent-browser fill @e7 "search query"

# 4. Re-snapshot after navigation/state change
agent-browser snapshot -i

# 5. Always close session when done (machine cleanup rule)
agent-browser close
```

## Rules
- Always prefer `snapshot -i` (interactive elements only) before dumping full page text.
- Always run `agent-browser close` before finishing a task so no headless browser processes linger.
- Never use `agent-browser` to bypass CAPTCHAs, bot checks, or authentication boundaries.
