---
name: decisions-prompt-improver
description: Grounded pre-execution clarification gate for DecisionsAI. Inspects local repo context first, passes clear requests straight through, and asks 1-4 concise clarifying questions only when ambiguity would materially change the architecture, UI, or destructive outcome.
---

# DecisionsAI Prompt Improver (Pre-Execution Gate)

Derived from the Prompt Improver hook pattern (`DVh5BtIiS_L`) and aligned with the owner's **Clarification and Scoping Default**.

## Decision Gate (Run Before Editing Code or Deleting Data)
1. **Read context first (never ask what the repo already answers):**
   - Check the relevant file, `AGENTS.md` / `.decisions/agents.md`, git status, or database schema before asking the user anything.
2. **Pass clear prompts straight through:**
   - If the objective, target surface, constraints, and acceptance criteria are unambiguous, **do not add ceremony** — execute immediately.
3. **Pause and ask 1-4 grounded questions ONLY when ambiguity materially changes the result:**
   - Destructive or irreversible actions (deletions, overwrites, production writes, reformatting).
   - Unclear product workflow, navigation model, role/permissions, or data schema.
   - Multi-component UI builds where layout/flow choices would force rework.
4. **Question Format:**
   - Ground every question in concrete facts observed in the codebase.
   - Offer a clear `(Recommended)` default option first so the user can approve in one click.
   - Proceed independently only with parts that are unambiguous and safely separable.
