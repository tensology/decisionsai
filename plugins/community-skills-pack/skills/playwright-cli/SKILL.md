---
name: playwright-cli
description: Use Microsoft's Playwright CLI for scoped browser interaction and verification of authorised web app flows from a terminal.
---

# Playwright CLI

For Decisions workflow steps, see `decisions-playwright`. For terminal checks, run the installed `playwright-cli` from a task scratch directory. Give the session a short, unique name. On macOS, set `TMPDIR=/tmp` for all commands in that session to keep the browser socket path short.

```sh
playwright-cli -s="$SESSION" open "$TARGET_URL"
playwright-cli -s="$SESSION" snapshot
playwright-cli -s="$SESSION" close
```

Take a fresh snapshot for element references after navigation or state changes. Exercise the expected flow and relevant failure states, resize to affected viewports, and use screenshots for visual inspection. Close the named session even if a check fails. Preserve existing browser sessions and keep only requested evidence.

See the [Playwright CLI repository](https://github.com/microsoft/playwright-cli) or run `playwright-cli --help` for the installed command set.
