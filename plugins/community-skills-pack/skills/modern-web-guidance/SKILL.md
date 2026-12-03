---
name: modern-web-guidance
description: Consult Google Chrome Modern Web Guidance for browser compatibility, native HTML/CSS/DOM patterns, accessibility, performance, and fallbacks when auditing or updating a web UI. Use under ui-ux-system for specific frontend implementation questions.
---

# Modern Web Guidance

Start with `ui-ux-system` for design and interaction decisions. Use Modern Web Guidance to check how to implement a particular finding within the project's browser support policy.

Use Node.js 22 or later. Search one generic web task at a time, then retrieve the best match by the ID returned from search.

```sh
DISABLE_TELEMETRY=1 modern-web-guidance search "accessible modal dialog"
DISABLE_TELEMETRY=1 modern-web-guidance retrieve "<guide-id>"
```

If the installed command is unavailable, run the same arguments with `DISABLE_TELEMETRY=1 npm exec --yes --ignore-scripts --package modern-web-guidance@1.0.3 -- modern-web-guidance`.

Check the guide's compatibility and fallback notes against the browsers the project supports. Apply a pattern when it fixes a verified issue and fits the existing stack. Use a legacy scan only when broad code modernization is in scope, then verify each result against the guide and rendered behaviour.

See [Google Chrome's Modern Web Guidance](https://github.com/GoogleChrome/modern-web-guidance) for the guide catalogue and CLI options.
