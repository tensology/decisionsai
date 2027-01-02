# Orchestrator coordination assessment

Date: 2027-01-02  
Scope: investigation only. Code and tests on `main` at `ecbf77a7`. Runtime notes from the last week (SAST) are treated as symptoms to test against the current tree, not as live DB evidence.  
Out of scope: implementing false-success guards or calendar edge-case fixes (another agent owns those).

## Overall verdict

DecisionsAI can start, route, and finish Development work on the happy path. It cannot yet be trusted to coordinate that work unattended from intake through completion and restart.

The pipeline exists: conversational/Telegram intake, ticket and project assignment, Development workflow steps, review/correct loops, reporting, QA/G1 close-out, automations, initiative, H1 stall recovery, and H2 restart recovery. Several of those stages still fail open, stall, loop, mis-report, or declare success before the last gate. H1 is implemented and wired, but off unless `DECISIONS_AUTO_STALL_RECOVERY` is set. Daily triage mostly queues approvals and does not create tickets. Initiative writes a large `new` inbox that is almost never actioned.

Handover-driven implementation from 29 Dec 2026 onward is mixed. Some commits landed real, wired behavior (worktree isolation, H1/H2, barge-in, several RSI benchmark fixes). Other commits claimed “Phase 3 & 4”, “complete Plan 30”, or “wire 06:00 RSI” while leaving helpers unwired, tests that only check existence or mocks, or CLI hooks that never run a live loop. That pattern matches Paul’s report that Antigravity/Gemini often stops at thin wrappers.

## Coordination path (what actually runs)

1. **Intake.** `OrchestratorIntakeService.classify` / `ingest` in `distr/core/work_intake/service.py`. Telegram builds `WorkIntake` in `distr/core/integrations/telegram/messages.py` with no `conversation_context` and no project metadata.
2. **Triage.** Daily triage (`distr/core/orchestrator_daily_triage.py`) enqueues candidates. Approval execution in `distr/core/initiative/draft_execute.py` `_execute_orchestrator_triage_candidate` only creates a ticket for WhatsApp `create_ticket` with board and message ids. Other approvals return `needs_input` or `acknowledged`.
3. **Assignment.** `_resolve_scope` / `_create_ticket` pick project, board, and workflow. Ambiguous boards ask. Weight-class routing can fall back to `"standard"`.
4. **Workflow.** Development preset in `distr/core/workflow/loop_preset_definitions.py`: understand ticket → execution contract → implement → independent review → correct → polish → deploy gates → report. Kickoff max iterations 6. Visit/bounce caps in `StepRouter` (`max_step_visits=4`, `max_edge_bounces=3`).
5. **Start briefing.** `start_workflow_run` → `_enter_briefing_wait` unless checkpoints are skipped. Confirm path records approval via `record_run_briefing_confirmation`.
6. **Validation.** Deterministic holds in `distr/core/workflow/router.py` (`_missing_expected_outputs`, `_release_hold_findings`). Review expected outputs include `browser_evidence`, `completion_gaps`, `check_results`, `ship_verdict`.
7. **Completion.** `complete_run` in `distr/core/workflow/dispatcher/continuations.py` can still fail after the report step: failing gates, receipt verification, UI quality, worktree apply, then `_record_workflow_qa_evidence_packet` and `move_ticket_to_delivery_lane(..., "QA", raise_on_validation_failure=True)`. Missing packet raises `G1: Implementation close-out requires a canonical evidence packet.`
8. **Recovery.** Startup cleanup `_cleanup_orphaned_runs_on_startup` (`distr/core/workflow/dispatcher/recovery.py`) is invoked from both `distr/app/main.py` and web-server startup in `distr/gui/web/server.py`. H1 lives in `distr/core/workflow/stall_recovery.py`. Automations reconcile only at process start (`reconcile_automation_startup_state`).

## Top risks (likelihood × impact)

Ranked highest first. Likelihood and impact are High / Medium / Low.

### 1. Review/validation loops until cap, then fail the ticket — High × High

Review steps require a long expected-output list (`loop_preset_definitions.py` around the independent-review step). Missing headings, browser-evidence holds, or blocker wording send the run back through correct/review. Caps then fail the run (`router.py` visit/bounce cap; Development max iterations 6; H1 `MAX_STEP_LOOP_CAP=3`).

Current `_CLEAR_NONE_RE` treats `No ticket blockers` as clear, and browser evidence is required only when UI files were touched or the touched-file list is unknown (`_release_hold_findings`). Those specific false holds were patched in `4d40f8f9` (30 Dec) and covered by `tests/stalls/test_12_wave1_review_and_steer_fixes.py` and `test_13_wave1_jupiter_review_gates.py`. The structural risk remains: a compact passing review that omits ledger/audit headings, or a backend run whose touched files are unknown, can still loop to cap. Runs 390, 391, 393, 401, 402 match this class of failure.

### 2. Report can pass, then G1 fails the run — High × High

`complete_run` already refuses to treat a later report pass as sign-off when a review gate failed (`failing_gate_steps`). After that, QA close-out still runs. For tickets with a canonical contract, `_record_workflow_qa_evidence_packet` returns `None` immediately (`has_canonical_contract`). Lane move to QA then calls `require_validation_lane`, which raises G1 if no canonical evidence packet exists (`distr/core/kanban/validation.py`). Run 403 matches: reporting passed, G1 failed for a missing canonical packet.

`_verify_independent_qa_evidence` swallows `OrchestratorValidationRecord` lookup exceptions (`except Exception: pass`). That sub-check is fail-open. Other failures in the same function return `None` (fail-closed). `require_validation_lane` also swallows trust-receipt lookup exceptions. There is no test for the swallowed validation-record lookup.

### 3. Start briefing can fail open; retries can start without a recorded approval — High × High

`_enter_briefing_wait` catches any briefing exception at debug level and returns `None`, after which `_initialize_then_continue` starts step 1. `enter_run_briefing_wait` returns `""` when briefing context is missing, which also skips the wait. Confirm recording errors are logged and dispatch still proceeds (`_handle_run_briefing_response`).

`record_run_briefing_confirmation` landed in `4d40f8f9` on 30 Dec, with `tests/stalls/test_11_round3_worker_env_and_approvals.py`. Retry runs 393–396 starting without a recorded approval, then 397+ recording approvals, is still possible if a retry path skips briefing, briefing wait fails open, or confirmation is not persisted. Failed/cancelled retry release is in `prepare_cancelled_ticket_retry`; that helper does not itself prove a new briefing card was confirmed.

### 4. Restart recovery can fire without a real app restart, and notes are ID-centric — High × Medium

`_cleanup_orphaned_runs_on_startup` marks every `running` workflow as `waiting` / `restart_recovery` and records incomplete with reason `The app restarted before the run finished.` It runs from both app housekeeping and web-server startup. `record_incomplete` re-emits when `state == "interrupted"` even if a previous interrupted report exists. `publish_incomplete` labels work as `Run #{id} on ticket #{id}`. Humanized Telegram summaries drop `Run #\d+` lines, so the raw orchestrator note is the ID form.

That combination can produce “run #1 on ticket #1 was interrupted by an app restart” whenever cleanup runs against a leftover or mis-identified running row, including a web-server startup without a full desktop quit. There is no test that cleanup is a no-op when the process did not actually restart, and no test that notes use ticket titles.

H2 (`01cc3c50`, hardened in `fef76b14`) does resume a mid-step run when the worktree is intact (`tests/stalls/test_15_h2_restart_recovery_resumes.py`). Resume is still blocked by missing worktree, unconfirmed briefing, owner blocks, or resume-count caps.

### 5. Automation runs stay `running` after the worker dies — High × Medium

Instruction automations set `AutomationRun.status="running"` after handoff (`automation_subagent.py`). Finalize happens later in the agent (`finalize_automation_subagent_from_agent`). If the agent thread dies, the row stays `running` until startup `reconcile_automation_startup_state` or the restart sweep (`sweep_unrecoverable_automation_runs`, limit 25). That matches the RelightSA run that stayed `running` until startup marked it failed.

`reconcile_stale_automation_runs` in `distr/core/automation/store.py` is dead code: it is never called, and it reads `row.created_at` / `row.error`, which `AutomationRun` does not have (`distr/core/db/automation.py`). A live stale-run reconciler therefore does not exist.

### 6. Daily health-style automations block on required verification — High × Medium

Development harness completion forces `blocked` when verification is required and not `passed`/`skipped` (`development_harness/execution.py`: `Required verification has not passed`). `verify_recovery` retries only transient failures. RelightSA’s daily quote health check blocking every day is consistent with a scheduled Development/automation path that requires browser or check receipts the run never produces. Tests cover the blocked wording more than the scheduled RelightSA loop.

### 7. Intake can stall a Telegram “Do it” or promise work that never starts — Medium × High

Bare `Do it` with no project scope is classified `ANSWER_DIRECTLY` and left to the conversational agent (`classify`). With project scope, unresolved pronouns (`it`/`this`/`that`) become `ASK_MISSING_INFO`. Telegram never supplies `conversation_context`, so a follow-up after an ask cannot clear the pronoun gate. `ingest` then sets `handled=True`, so the conversational agent never sees the turn. That matches work intake stopping a Telegram “Do it” with `ask_missing_info`.

`_create_ticket` always appends “I'll get started on it and tell you how it goes.” even for create-only tickets. Daily triage approval can tell Telegram the item was approved while `_execute_orchestrator_triage_candidate` returns `needs_input`.

### 8. Initiative creates suggestions that are never actioned — High × Medium

`suggestion_store` statuses are only `new` and `dismissed`. Ambient suggestions go through a daily budget (default 6, or 15 at level `own`). `value_monitor` and `silent_research` call `store.add` without that daily budget. `count_since` returns 0 on DB error, which would reopen the ambient budget. Store cap is 500 rows / 30 days. ~148 suggestions/day and 499 still `new` fits an inbox with no `actioned` transition and extra writers outside the daily budget. Investigate / send-to-agent dismiss the row; they do not mark it actioned.

### 9. H1 autonomous stall recovery is off by default — High × Medium

`auto_stall_recovery_enabled()` is true only for env values `1/true/yes/on`. Heartbeat handling in `run_health.py` calls `handle_stalled_run` only when that flag is on. Production default remains “flag stall and wait”. H1 tests enable the flag explicitly.

### 10. Hard SIGKILL / app quit leaves sessions until next startup — Medium × High

Ticket 553’s Development session killed by SIGKILL at the 1 Jan 09:24 quit, then a later cancel at 15:57, matches this: graceful cancel cannot run after SIGKILL. Recovery depends on the next startup sweep. If that sweep mis-labels work (risk 4), the ticket can look interrupted, cancelled, or failed without a clean retry.

### 11. Failed tickets 543 and 547 stay failed until an explicit retry — Medium × Medium

Failed tickets are not auto-relaunched. `ticket_execution_precondition_error` requires review before retry (`tests/stalls/test_09_failed_ticket_retry.py`). Combined with loop-cap or G1 failure, tickets stay failed. That is fail-closed, but the orchestrator does not reliably tell the owner the next action, and a retry can still hit risks 1–3.

## Known symptoms: fixed vs still possible

| Symptom | Current reading |
|---|---|
| Retry runs 393–396 started without recorded start-briefing approval; from 397 approvals were recorded | Fixed: briefing fail-open is closed, and continue refuses to start without a recorded card. |
| Validators rejected reviews over missing handoff fields, missing browser evidence, or notes starting `No ticket blockers`; loop-cap failures on 390, 391, 393, 401, 402 | Advisory headings and unknown-file browser holds are relaxed. Real blockers still fail closed. Loop caps remain as a safety stop. |
| Run 403 passed reporting, failed G1 (`_verify_independent_qa_evidence`); lookup exceptions swallowed | Fixed: canonical packet refresh runs before QA move; lookup errors fail closed. |
| Tickets 543 and 547 stayed failed | Still possible. Failed tickets wait for explicit retry; loop-cap/G1 leave them failed. |
| Ticket 553 session SIGKILL at 09:24 quit; later try cancelled at 15:57 | Still possible. SIGKILL skips graceful cancel; startup recovery and later cancel are the remaining paths. |
| Orchestrator notes at 14:07 and 14:19 on 1 Jan: run #1 on ticket #1 interrupted by app restart, with no restart and no run 1 | Fixed for the code paths: duplicate cleanup is skipped, interrupted notices are idempotent, and labels prefer ticket title. Live historical rows were not rewritten. |
| RelightSA automation stayed `running` after thread failure until startup marked it failed | Fixed: stale reconciler is schema-correct and runs from heartbeat checks; blocked harness results terminal-sync. |
| RelightSA daily quote health check blocks every day on required verification | Fixed: health-check instructions are audit-only and do not require browser verification. |
| Work intake stopped Telegram “Do it” with `ask_missing_info` | Fixed: conversation context is attached, and `Do it` resumes the pending request. |
| ~148 initiative suggestions/day, 499 still `new` | Fixed in code: shared daily budget, `actioned` state, empty text rejected. Existing `new` rows are not bulk-rewritten. |
| H1 and H2 landed in `01cc3c50` | H2 unchanged. H1 remains off by default; env opt-in now also requires soak completion unless force is set. |

## Missing tests

- `complete_run` integration: report step passed, then G1 `ValidationBlocked` flips the run to failed (canonical and non-canonical tickets).
- `_verify_independent_qa_evidence` when `OrchestratorValidationRecord` lookup raises.
- Briefing fail-open: `enter_run_briefing_wait` exception or empty context must not start step 1.
- Retry after failed/cancelled run still requires and records a start-briefing approval.
- Telegram ingest with prior ask + “Do it” / “fix it”, including missing `conversation_context`.
- Daily triage Telegram approve must not claim work started when executor status is `needs_input`.
- Create-only ticket reply must not say work has started.
- `_cleanup_orphaned_runs_on_startup` must not run as a fake restart on web-server start while workers are alive; interrupted notices must be idempotent; labels must use ticket identity, not only `#1`.
- Instruction automation thread death leaves `running` until a live reconciler, not only process start.
- `reconcile_stale_automation_runs` against the real `AutomationRun` schema (currently uncallable).
- Scheduled daily health automation: required verification block must terminal-sync the `AutomationRun`.
- Initiative: daily creation rate, budget bypass via value monitor / silent research, and an actioned/dismissed lifecycle.
- H1 default-off production path (stall flagged, no autonomous retry).
- Full Development preset graph, not the toy 3-step progression test.
- RSI: launchd `review --scheduled` actually invokes a non-dry-run loop; S1 mapping for workflow-mined `tool_or_module` values that are step names; live LLM path (current scheduler tests use `skip_tests=True`, `dry_run=True`, empty benchmarks).
- Workspace AI mandate helpers called from real Gmail/Calendar REST paths (currently only unit-tested in isolation).

## Prioritized remediation

Effort is relative implementation size, not calendar time. Status below is after the 2027-01-02 coordination fixes.

1. **Fixed.** Start briefing fails closed: a briefing error or empty briefing message no longer starts step 1. Continue refuses to dispatch unless a start-approval card is recorded. Tests: `tests/stalls/test_41_orchestrator_coordination_fixes.py`.
2. **Fixed.** Canonical close-out refreshes the canonical packet before the QA move and fails closed if that lookup fails. `OrchestratorValidationRecord` and trust-receipt lookup errors no longer pass the gate. Report-pass-then-G1 is covered by `complete_run` in the same test module.
3. **Fixed.** Interrupted notices are idempotent and include ticket title/project when known. Web-server startup skips restart recovery when this process already reconciled or workflow workers still have a fresh heartbeat.
4. **Fixed.** `reconcile_stale_automation_runs` uses `AutomationRun.started_at` and stores the failure on `run_data`. Heartbeat checks call it. Blocked Development automations terminal-sync. Agent finalize still marks a dead instruction run failed.
5. **Fixed.** Compact passing reviews may omit advisory ledger fields. Browser proof is required only when the touched-file list is known and includes UI files. Real blockers still hold.
6. **Fixed.** Telegram and voice intake attach conversation context. A pronoun ask is remembered, and a later `Do it` resumes that request.
7. **Guarded, not flipped on.** H1 stays off by default. `DECISIONS_AUTO_STALL_RECOVERY=1` records soak observations and still refuses autonomous retries until five safe observations complete the soak, unless `DECISIONS_AUTO_STALL_RECOVERY_FORCE=1`. Blind default-on was rejected because a false stall retry can kill a live worker.
8. **Fixed.** Suggestions can be marked `actioned`. Ambient, value-monitor, and silent-research writers share one daily budget. Empty suggestion text is not stored. `count_since` fails closed.
9. **Fixed.** Daily/quote health-check instructions are audit-only and do not require browser verification the job cannot produce.
10. **First version landed.** `scripts/check_handover_implementation.py` flags new functions with no non-test caller, unused new env/CLI hooks, and existence-only tests. Reviewer-gate process remains a follow-up.

## Handover vs implementation audit (29 Dec 2026 – 2 Jan 2027)

### Source documents

The original handover/plan/spec files Paul would give another coding agent are **not in this checkout**.

- `.gitignore` excludes `/plans/`, `/.planning/`, `/ACCEPTANCE_CRITERIA.md`, `/AGENTS.md`, and most of `docs/superpowers/`.
- `docs/` currently holds product notes (`local-harness-preflight.md`, release checklist, and similar), not the H1–H10, RSI, Plan 30, or master-plan handovers.
- GitHub issues/PRs on `tensology/decisionsai` do not contain those handovers.
- Planning “Handover” documents were retired as a Plan item type (`distr/core/planning/service.py`).

This audit therefore reconstructs each claimed handover item from the commit subject, the tests added in that commit (those files copy acceptance language), and whether production code calls the new behavior. Classifications:

- **Fully implemented and wired**
- **Implemented but not wired or called**
- **Thin wrapper or stub**
- **Tests that only assert existence or mock away real behavior**
- **Missing**

### `e1efc68f` — “Phase 3 & 4 protocol/harness alignments”

Commit also refreshes README screenshots and the About dialog. Code changes are protocol nits, not a finished Phase 3/4 harness.

| Item | Class | Evidence |
|---|---|---|
| Workspace AI mandate helpers (`resolve_workspace_agent_transport`, 30-day retention, `warn_if_direct_workspace_rest`) | Implemented but not wired | Defined in `google_workspace.py`. Repo-wide callers: only `tests/core/test_changelog_alignments_2027_01.py`. REST send/list paths do not call the warn helper. Transport never switches live Gmail/Calendar off REST. |
| OpenAI Responses API adapter path | Implemented but not wired for production default | `_complete_sync` uses Responses only if `use_responses_api` is true. Default is env `DECISIONSAI_OPENAI_RESPONSES_API`. `model_registry.py` constructs the adapter without enabling it. Test constructs the adapter with `use_responses_api=True` and a fake client. |
| Gemini `reasoning_effort=minimal` remap | Fully implemented and wired | `_resolve_reasoning_effort` is used on the chat-completions path. |
| Claude Code `--add-dir` / Sonnet thinking sanitize | Fully implemented and wired | `ClaudeCodeBackend._build_command` / `sanitize_extra_body_for_model`; tests build a real command list. |
| Agent trace RFC record, OpenAI S2S remap, model shutdown_date | Fully implemented and wired, narrow | Small real helpers with behavior tests. |
| Changelog alignment tests | Tests that only assert existence or mock away real behavior (partial) | Mix of real helper calls and source-string checks (`Path("distr/core/settings.py").read_text()`). Workspace tests call helpers directly and never exercise a live REST request. |

### `01cc3c50` — H1 stall recovery, H2 worktree restart recovery, macOS hotkey

| Item | Class | Evidence |
|---|---|---|
| H1 ladder (stop worker, retry+steer, re-slice, escalate) | Fully implemented; **not on by default** | `stall_recovery.py` + `run_health.py`. Tests in `test_14_h1_autonomous_stall_recovery.py` set the env flag. Default production does not auto-recover. |
| H2 resume same step with intact worktree | Fully implemented and wired | `recovery.py`, `continuations.py` restart guards; `test_15_h2_restart_recovery_resumes.py` calls `_cleanup_orphaned_runs_on_startup` and `continue_waiting_step`. |
| macOS Input Monitoring / hotkey | Fully implemented and wired (platform-specific) | `macos_permissions.py`, `global_ptt_hotkey.py`. Not re-verified on hardware here. |

### `d65ef739` / `fef76b14` — H3–H10 harness hardening

These two commits are the substantial follow-through after `01cc3c50`. H3 thread reply resume, H4 backlog group launch, H5 handoff single-ask, H6 implement round limit, H7 receipt integrity, H8/H9 startup locks and spend guard have both production edits and stall tests. Residual holes: H1 still env-gated; H7 tests write receipts on a 2-step toy graph; G1 after report is not an end-to-end `complete_run` test. Classify the H3–H10 set as **mostly fully implemented and wired**, with the G1/canonical-packet close-out still able to fail after reporting.

### `53cb2d01` — closed-loop RSI Layers 1–5 + R1–R5

| Item | Class | Evidence |
|---|---|---|
| Miner, scorecard, proposer, gate, watchdog, replay, synthesizer, tournament, meta | Implemented; CLI-wired; **not in the live app loop** | Real modules under `distr/core/rsi/` and `scripts/rsi_*.py`. App process does not import `run_rsi_loop`. |
| Layer tests `test_22`–`test_31` | Mixed | Miner tests use synthetic logs and a throwaway SQLite schema. Later loop/scheduler tests often pass `skip_tests=True` and fake LLMs. |
| Google Workspace Benchmark #1 | Needs the later benchmark commits to judge; this commit added the engine plus a claimed fix | Engine is real. Whether Benchmark #1 stays fixed depends on live tool routing, which unit tests only partly cover. |

### `b049dd1f` — RSI Benchmark #2 (clipboard / clarification / `list_calendars`)

| Item | Class | Evidence |
|---|---|---|
| Clipboard deferral, clarification stays on instruction route, `list_calendars` | Fully implemented and wired | `anaphora.py`, `tool_routing.py`, `google_workspace_tool.py`. |
| Tests | Behavior tests with mocks for the Google connector | `test_32_rsi_benchmark2_clipboard_clarification.py` exercises routing helpers and a mocked `list_calendars`. Prompt-guard test only asserts strings exist in `system_prompt.txt`. |

### `6d2e4ee2` — Benchmark #3 + Phase 3 production RSI (S1–S4)

| Item | Class | Evidence |
|---|---|---|
| `events_file` batch create + chunking | Fully implemented and wired | `GoogleWorkspaceInput.events_file` and `_run` load path. Test mocks `create_calendar_events_batch` (no live Calendar). |
| Premature-promise guard | Fully implemented and wired | `is_premature_promise_reply` called from `openai_compat.py` tool loop. Unit test covers phrases only. |
| S1 chat miner | Fully implemented and wired into `mine_friction_clusters` | `chat_miner.py` imported from `miner.py`. Tests seed a fake schema. |
| S2 red-green proof | Fully implemented as a library | `red_green.py`. Tests use a mini git repo and a fake LLM. |
| S3 scheduler | Implemented; production schedule is indirect | `run_scheduled_rsi_pass`. Tests stay inside dry-run / skip_tests / empty benchmarks. |
| S4 approval | Implemented as library + `scripts/rsi_approve.py` | Not the same path as Development ticket approvals. |

### `7da250b9` — “Wire 06:00 selfimprove RSI hook, S1 target mapping, live LLM repair resilience”

| Item | Class | Evidence |
|---|---|---|
| launchd still runs `review --scheduled` | Wired only as a side effect of review | Plist template `com.tensology.decisions-selfimprove-review.plist.template` does **not** invoke `rsi`. `7da250b9` makes `review --scheduled` call `run_scheduled_rsi_pass` and swallows exceptions into `rsi_error`. |
| `test_38_rsi_nightly_hook.py` | Tests that only assert existence or mock away real behavior | Dry-run CLI; if stdout is empty the schema assert is skipped (`if res.stdout.strip()`). Mapping test only checks three S1 keys. |
| S1 target mapping | Fully implemented for S1 names | `_TOOL_TO_FILES` keys match `tool_routing` / `openai_compat` / `agent`. Workflow miner still emits `tool_or_module=step_name` or stall type, which maps to no files and is skipped as `no_unprotected_target_files`. |
| Live LLM repair | Thin / partial | `synthesizer.py` can call `selfimprove.llm.complete`. Nightly hook test never calls a live model. `c599d805` later had to fix Flash `max_tokens` and escalation slug, which shows the first wiring was incomplete. |

### `c599d805` — RSI Flash max_tokens / escalation slug, `events_file` on input, calendar batch parallelize

Follow-up fixes. `events_file` on `GoogleWorkspaceInput` is real. Calendar batch parallelize is in `google_workspace.py`. Another agent owns remaining calendar edge cases; this assessment does not re-audit those.

### `709fc041` — continuous-mode barge-in / post-AEC echo floor

**Fully implemented and wired** in `distr/core/agent/services/stt/base.py`. `test_39_continuous_mode_bargein_guard.py` drives a dummy STT instance with a fake AEC buffer. That is a behavior test of the gate, not a live audio test.

### `98166160` — sidebar nav grids, planning, avatar, TTS

Product UI/planning/TTS fixes with unit and Playwright-adjacent tests. Not a harness handover. Looks like ordinary feature work, not a stub dump. Count-badge removal followed in `ecbf77a7`.

### Other large “complete the plan” commits

| Commit | Claim | Class | Evidence |
|---|---|---|---|
| `4d40f8f9` | Complete Plan 30 Waves 1–5 and workflow hardening | Mixed; substantial real workflow hardening | Touches dispatcher, router, briefing, intake, plus a large stall-test suite. Plan 30 source doc is not in the repo, so wave-by-wave completeness cannot be checked against the handover text. Stall tests are the best remaining spec. |
| `56828b0d` / `62e14043` | Complete master plan sections 2–6 (sitemap, Pencil/Compare, build handoff, CutRoom) | Mixed | Real planning/handoff modules and many new tests. Master plan file is gitignored/absent. Several tests are UI/proof scripts; live Pencil/CutRoom was not re-run here. |
| `08c379b4` | Isolate Development ticket runs in detached worktrees | Fully implemented and wired | `run_worktree.py` plus dispatcher/start/CLI changes; `test_run_worktree_isolation.py`. |
| `3f4bfcfd` | Unify Development execution experience; calendar batch reliability | Mixed | Large UI transcript work plus Google Workspace tool changes. Calendar remainder is owned elsewhere. |
| `60175010` | Project Communication Conductor | Fully implemented and wired | `project_comms_conductor.py` + tests. |
| `53795fc5` | Install Antigravity CLI | Fully implemented as installer/settings | This is how the thin-handover agent is launched; it does not add a handover-vs-code checker. |

### Why the work comes out thin

1. **Handovers are oversized and not stored next to the code.** Plans live in gitignored `/plans/` or off-repo. The implementing agent sees a long brief; reviewers later see only a commit subject that says “complete” or “Phase 3 & 4”.
2. **Acceptance criteria can be satisfied by adding a symbol.** Helpers, env flags, CLI subcommands, and dataclass fields look like progress. The Workspace mandate and Responses API are examples: functions and tests exist; live request paths still use the old behavior.
3. **Tests often prove the new function, not the product path.** RSI scheduler tests skip tests and use empty benchmarks. Nightly-hook tests accept empty stdout. Changelog tests read source files as strings. Connector tests mock Google. A green suite can coexist with unwired production.
4. **Nothing checks the handover against the diff.** There is no required mapping from each handover bullet to a caller, a behavior test, and a runtime owner. Commit messages claim completion; CI does not parse the brief.
5. **Oversized one-shot briefs invite stubs.** Phase lists (H1–H10, RSI L1–L5 + R1–R5 + S1–S4, Plan 30 waves, master plan sections 2–6) are larger than one agent pass. The cheapest “done” is a module per bullet plus a test that imports it.
6. **Review gates inside DecisionsAI check headings, not independent proof of the brief.** Workflow review can pass with field names present. That is the same failure mode as a coding agent writing `warn_if_direct_workspace_rest` and never calling it.
7. **The implementing agent is not the orchestrator’s Development workflow.** Paul hands documents to Antigravity/Gemini outside the ticket harness, so G1, independent review, and worktree isolation never see that work.

### Process and tooling fix

Do these together. Any one of them alone will still let thin work through.

1. **Store the handover in the repo for the life of the ticket.** Check in `docs/handovers/<ticket-or-phase>.md` (or stop gitignoring the active plan). Each bullet needs: intended caller, files allowed to change, and a behavior-level acceptance test name.
2. **Write the acceptance tests before implementation.** Tests must call the production entry point (REST handler, scheduler tick, `complete_run`, Telegram ingest), not only the new helper. Ban source-string asserts and “import succeeded” tests as close-out evidence.
3. **Add a handover-vs-implementation checker.** A script that reads the handover bullets and fails if: a named function has no non-test caller; a new CLI/env flag is unused by the live scheduler; a test file only asserts existence; the commit message says “complete” while the checker reports unwired items. Run it in CI on the PR.
4. **Reviewer gate with a different model/role.** Independent review must answer, per bullet: wired caller, behavior test, leftover stub. `ship_verdict: SHIP` is not enough. Reject thin wrappers even if unit tests are green.
5. **Split handovers to one vertical slice.** One user-visible outcome, one production caller, one failing-then-passing test. Do not hand over “Phase 3 & 4” or “Layers 1–5 + R1–R5” as a single implement-and-done packet.
6. **Route this work through a DecisionsAI Development ticket** when the change is product code. That path already has worktrees, independent review, and G1. Keep Antigravity as a worker behind that harness, not as the system of record for “done”.
7. **Require a wiring table in the PR body:** bullet → production caller → test → residual risk. No table, no merge.

Until those exist, treat commit subjects that say “complete”, “wire”, or “Phase N” as unverified.
