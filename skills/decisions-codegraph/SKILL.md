---
name: decisions-codegraph
description: >-
  Answer "how does X work" in a codebase: locate code, trace call paths and what
  calls a symbol, and check blast radius from the shared DecisionsAI code graph
  in one call (decisions_explore, decisions_node, decisions_blast_radius). Use
  in any indexed codebase when asked how something works, what calls a symbol,
  or what a change would affect. Skip for repositories without a
  .decisions/graph.json marker, and for unindexed files (configs, docs, new files).
metadata:
  tier: hub
  category: codegraph
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_explore decisions_node decisions_blast_radius
---

# DecisionsAI Code Graph

## Overview

The graph is indexed once per workspace and shared by every agent on the machine. One
`decisions_explore` call returns verbatim line-numbered source for the primary symbols, call
paths between them, and the blast radius of the change — instead of a grep/read loop.

## When to Use

- Use at the start of understanding any task in a repo that has `.decisions/graph.json`.
- Use to trace a flow from A to B (`decisions_explore` with both symbol names).
- Use before editing to check what depends on a symbol (`decisions_blast_radius`).
- Skip when the repository is unindexed, or the question is about configs/docs not in the graph.

## Process

1. Call `decisions_explore` with the question or the exact symbol names (one call, not a loop).
2. **Treat returned source as already read** — do not re-read those files or re-verify with grep.
3. For a single symbol's detail (callers, callees, imports) call `decisions_node`.
4. For dependents before a change call `decisions_blast_radius` (or read it from explore).
5. If the workspace reports `workspace_not_indexed`, fall back to built-in search (or ask to
   index it) and say so in the completion note.

## Red Flags

- Grepping the same symbol after `decisions_explore` already returned its source.
- Re-reading whole files that the graph answer already quoted with line numbers.
- Treating an ambiguous match (multiple symbols with one name) as the primary without checking
  the path/qualified name in the response.
- Editing from line numbers when the response marks a file `stale: true` or its `sha256`
  differs from the file on disk — re-run explore first.

## Verification

- The task says how many graph calls answered it (aim for 1 explore, ≤1 node, ≤1 blast radius).
- Every cited line comes from the verbatim numbered source block, not from memory.
- If the graph could not answer, the note says "used built-in search because …".
