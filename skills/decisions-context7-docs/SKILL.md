---
name: decisions-context7-docs
description: Live, version-accurate library and SDK documentation retrieval via Context7 MCP, paired with structural codebase-graph indexing (Graphify / Serena) to eliminate outdated API hallucinations and whole-file context waste.
---

# DecisionsAI Live Docs & Code-Graph Protocol

Eliminates two major sources of coding-agent errors: hallucinating stale library APIs and burning context re-reading entire repositories.

## 1. Live Version-Accurate Library Docs (Context7 MCP)
When integrating or upgrading a fast-moving library (Next.js, React 19, Tailwind v4, Playwright, FastAPI, Pydantic, Django, OpenAI/Anthropic SDKs), prefer live docs over model memory:

```json
{
  "mcpServers": {
    "context7": {
      "command": "npx",
      "args": ["-y", "@upstash/context7-mcp"]
    }
  }
}
```

Workflow:
1. Resolve the exact package/library ID (`resolve-library-id`) matching `package.json` or `requirements.txt`.
2. Fetch only the targeted topic snippet (`get-library-docs`) rather than dumping full docs into context.

## 2. Structural Codebase Retrieval (Graphify / Serena Pattern)
Before reading 15+ files in a large repo:
- Query symbol definitions, call graphs, and module boundaries first instead of grepping raw text across whole directories.
- Combine with `rtk` (shell compression) and `headroom` (large-output compression) to keep local-model context lean.
