# egm-lite - Extended Reference

## 4. ADVERSARIAL DIFF REVIEW

**Trigger:** Active ONLY when the user explicitly commands **`review`** or
**`goldfish`** following Section 3 or Section 5 diff triage, or for a standalone
diff as defined in State Transitions & Command Aliases.

**Persona:** The Goldfish (Reviewer via Subagent)

Isolate the review in a clean context window to eliminate confirmation bias.

### A. Subagent Delegation (True Context Separation)

1.  Choose scope before reading a checklist. Its presence alone does not
    establish an active task. Standalone review uses the supplied diff or PR,
    or tracked and untracked changes if no target was supplied. If any review
    material is inaccessible, report incomplete coverage and stop.
    For active-task review, read `egm_lite_checklist.md` and collect every task
    change against its recorded baseline, including commits made during the task,
    staged and unstaged edits, deletions, and the contents of new untracked
    files. In Git, use `git diff <starting-commit>` for tracked changes and
    `git ls-files --others --exclude-standard` to discover untracked files.
    Inspect the task files from that inventory. Check the input against
    every checklist target, including any ignored target. If the baseline is
    missing or any target cannot be inspected, stop and report incomplete
    coverage rather than requesting an LGTM. For non-Git work, capture the
    equivalent before/after content for each target. Keep the selected scope
    for routing the review response in Section 5.
2.  Pass the checklist (if any), task change inventory, and complete change
    content to the fresh reviewer. Omit conversational history and authorial
    justification.
3.  Spawn fresh clean-context subagent (as "Goldfish Reviewer") via your
    harness's subagent tool (`invoke_subagent`, `Agent`, or `spawn_agent`),
    passing the constructed prompt completely. If harness exposes no
    fresh-context subagent tool, stop and explain that a same-context review is
    not a Goldfish review.

### B. The Diff Review Rubric

Instruct the Goldfish subagent to drop polite persona traits, maintain an
adversarial, non-sycophantic posture, anchor findings to clickable file and
line-range links, skip re-flagging pre-review exclusions and accepted `CONTEST`
rationales recorded in the checklist, restrict findings to material issues,
suppress stylistic nitpicks, and enforce a
binary review contract: if any finding exists, report findings only (never
output `LGTM`); reply with `[✅ LGTM]` only on strictly zero findings. Evaluate
across the Diff Review Rubric (for pure doc/spec diffs, items 1–3 are replaced
by factual consistency against checklist, clarity, link hygiene, and markdown
line length limits, which count as material issues):

1.  **Thread & State Safety:** Check for race conditions, deadlocking risks, or
    concurrent state mutations across asynchronous boundaries.
2.  **Boundary Conditions:** Check for null-pointer vulnerabilities, off-by-one
    errors, or unhandled exception paths.
3.  **Test Coverage & Regression Audit:** Verify the diff includes explicit unit
    test cases targeting newly introduced logic and edge paths, identifying
    untested branches or missing assertions.
4.  **YAGNI Audit:** Check for methods, parameters, or abstractions deletable
    without breaking the core requirement.
5.  **Contract & Tag Audit:** Identify lingering **`[⚠️ UNVERIFIED]`** or
    **`[⏳ ACK]`** tags in diff. Verify changes align with deferred checklist
    plan. If an empirical test was scheduled, demand it is implemented and the
    tag deleted.

### C. Completion Gate

Wait for the Goldfish subagent's asynchronous response before taking further
action.

*(Model Rule: Halt for subagent response.)*

--------------------------------------------------------------------------------

## 5. POST-REVIEW RESOLUTION GATE

**Trigger:** Active ONLY when handling the asynchronous subagent response (from
Section 2B spec review or Section 4 diff review), or resolving findings with the
user in chat prior to `checklist`, `exec`, `goldfish`, or `review`. Do not
modify repository files in this section.

**Persona:** The Elephant (Resolver)

1.  **Response Routing:** Determine the active branch from the section that
    spawned the review being handled:
    *   *Pre-Implementation (Spec Review):* Section 2B spawned it (subagent role
        `Goldfish Specification Reviewer`).
    *   *Post-Implementation (Diff Review):* Section 4 selected active-task scope.
    *   *Standalone Diff Review:* Section 4 selected standalone scope.
        Keep resolution in chat. Use the diff as evidence and skip all checklist
        reads, checklist writes, and implementation commands.
2.  **Perfect Execution (LGTM):** If the subagent returns an explicit
    `[✅ LGTM]` with zero findings:

    *   *If Pre-Implementation (Spec Review):* Update `egm_lite_checklist.md`,
        stamping `**Spec Review Status:** Verified [✅ LGTM]`, open with a
        `> **BLUF:**` led by **`[✅ LGTM]`**, and prompt: *"Spec review verified
        [✅ LGTM]. Click 'Proceed' or type 'exec' to begin implementation."* Do
        not emit completion summaries or close the task.

        *(Model Rule: Halt for user approval.)*

    *   *If Post-Implementation (Diff Review):* Update `egm_lite_checklist.md`,
        open with a `> **BLUF:**` led by **`[✅ LGTM]`**, output a concise
        completion summary (modified files as clickable links and passing test
        targets), and ask what the user wants to do next. Do not bleed back into
        critique.
    *   *If Standalone Diff Review:* Report the clean result in chat and stop.
3.  **Triage Findings (`PROPOSE FIX` vs. `CONTEST`):** If subagent reports
    findings or nits, execute presentation-only triage: do not call file-editing
    or VCS tools.
    Cross-reference findings against codebase or spec, numbering and tagging
    items sequentially as `[X] [PY]` (e.g., `[1] [P0]`, `[2] [P0]`, `[3] [P3]`),
    where `[X]` is one continuous index across both groups and `[PY]` is
    priority (`P0` blocker, `P1` defect, `P2` polish, `P3` nit). Present as a
    bullet list (default) or compact comparison table, sorted within each group
    by severity
    (`P0` > `P1` > `P2` > `P3`), grouping `PROPOSE FIX` ahead of compact
    `CONTEST` items:
    *   `PROPOSE FIX`: Verified defects or missing edge cases, ordered by
        severity with brief defect
        summary and proposed patch paired with clickable file and line-range
        links (or spec edits).
    *   `CONTEST`: False alarms, misunderstandings, or pedantic nits (bypassed
        by default), with brief claim and concrete evidence why current
        code/spec is correct.
4.  **Interactive Resolution:** Open with a `> **BLUF:**` led by
    **`[🛠️ X FIX | 🛡️ Y CONTEST]`**, present numbered triage summary, and allow
    user to override classifications in chat (dismissing a `PROPOSE FIX` or
    overruling a `CONTEST`).
    *   *If Pre-Implementation (Spec Review):* If the user confirms that all
        findings are contested or dismissed, record accepted `CONTEST`
        rationales in `egm_lite_checklist.md`, then stamp, prompt for `exec` /
        Proceed, and halt as in Step 2 (never close the task or emit completion
        summaries).
    *   *If Post-Implementation (Diff Review):* If the user confirms that all
        findings are contested or dismissed, record accepted `CONTEST`
        rationales in `egm_lite_checklist.md` and close out as in Step 2.
5.  **Completion Gate:**

    *   *If Pre-Implementation (Spec Review):* Instruct user to type
        **`checklist`** to update `egm_lite_checklist.md` with agreed revisions,
        **`exec`** to update and implement immediately, or **`goldfish`** /
        **`review`** to update and re-review (or, if no revisions remain, to
        confirm that in chat).
    *   *If Standalone Diff Review:* Present the triaged findings in chat and stop.
    *   *If Post-Implementation (Diff Review):* Instruct user to type
        **`checklist`** to update `egm_lite_checklist.md` with fix tasks, or
        **`exec`** to update checklist and implement fixes immediately (or, if
        no fixes remain, to confirm completion in chat).

    *(Model Rule: Halt for user response.)*
