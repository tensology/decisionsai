# False-success defense

DecisionsAI has a recurring bug class: a tool or turn is recorded as completed, or the assistant tells the user "sent", "done", "created", or "I can't check", when the real side effect never happened, partly happened, or was never attempted.

This plan names where that class enters the system, ranks fixes, and records how each fix is tested. The first implementation slice lives on the same change as this document.

## Bug class

False success is any user-visible or audit-visible claim of completion that is not backed by evidence from the same turn.

Observed examples (SAST):

| When | What the system claimed | What actually happened |
|---|---|---|
| 2 Jan 16:50 | Voice note tool completed; assistant said "Sent." | TTS wrote a wav, `send_to_telegram` carried empty text, remote worker returned early, nothing uploaded. Landed as `85f245a6` (#10): voice notes now wait for a delivery ack. This slice does not redo that path. |
| 29 Dec | `build_tool` recorded completed | Compiler failed with HTTP 401. Result text was `Error building ...`, which the old classifier did not treat as an error. |
| 29 Dec | Jira staging step STK-10 announced | Nothing was staged. |
| 28 Dec | `send_file_to_telegram` reported a send | A different temp image was sent. |
| 1 Jan 18:25 | "Batch creation works. Let me push all 13 week batches." | 1 of 942 prepared events existed; the turn ended. |
| 1 Jan 12:27 | Assistant said it could not check whether a shop was open | Zero tool calls; `web_search` was not offered. Later live-lookup work covers much of this. |
| 1 Jan 15:13 | Turn hung ~16 minutes | `execute_code` ran a recursive filesystem scan. Per-tool timeout was skipped whenever ProgressWatch was attached; the turn ceiling is 30 minutes. |
| 29 Dec | Cancelled Telegram turn stored a reply | Unrelated reply persisted after cancel. |
| 1 Jan ~18:07, chat 2565 | Clipboard protocol intake, `list_calendars`, re-asked start date | Clipboard was not injected on main-chat `process_chat_input`; voice injection truncated at 4000 chars. Commits `b049dd1f`, `c599d805`, and `6d2e4ee2` fixed fast-action hijack, `list_calendars`, events_file batching, and premature-promise retry. Remaining fragility is listed below. |

## Where it enters

1. **Tool result vs audit status.** Providers call `record_tool_execution(..., "completed")` whenever `_run` returns. Truth depends on `classify_tool_result_status`. The old classifier required an `Error:` prefix, so `Error building deterministic capability: HTTP 401` stayed completed.
2. **Queued hand-off tools.** `send_voice_note_to_telegram` and `send_file_to_telegram` return success-shaped text after `event_queue.put`, before Telegram confirms a message or file id.
3. **Partial batches.** Calendar batch summaries can say `created 1, failed 0, input rows 942` if the connector returns a short row list. The assistant can still claim the protocol is done.
4. **Claim guards that only inspect zero-tool turns.** `action_claim_guard` intercepts "I've sent" when no tool ran. It does not compare a post-tool "Sent." against receipts.
5. **Premature promises.** `is_premature_promise_reply` retries twice on the OpenAI-compatible path. After two retries the promise could still be saved. Anthropic and Ollama had no equivalent rewrite.
6. **Timeouts.** OpenAI-compatible `_run_tool_with_timeout` skipped `wait_for` when `_run_progress_watch` was set. Anthropic, Ollama, and BackgroundChain had no per-tool wall clock. ProgressWatch hard ceiling is 1800s.
7. **Clipboard intake.** Voice turns injected clipboard text, truncated to 4000 characters. Main-chat `process_chat_input` never injected it. A 90-day protocol pasted for chat 2565 could be lost even after the fast-action hijack fix.
8. **Parameter memory.** Clarification routing now keeps tools enabled, but nothing pinned "4 January" across turns, so the model could re-ask.
9. **Cancelled turns.** Cancellation paths can still persist a fallback or previous reply. This slice does not fully close that path.

## Ranked fixes

| Rank | Fix | Effort | Status in this slice | How it is tested |
|---|---|---|---|---|
| 1 | Uniform outcome contract: `completed` requires a non-error result; partial batches and queued sends are distinct statuses | M | Implemented in `distr/core/agent/tool_outcome.py`, wired through `tool_audit.classify_tool_result_status` | Unit + Hypothesis over error prefixes, HTTP 401, batch counts, queued send text |
| 2 | Claim vs receipt guard: rewrite "Sent"/"Done"/"created all N" when this turn's receipts do not back the claim; append a JSONL audit record | M | Implemented in `distr/core/agent/claim_receipt_guard.py`, hooked into follow-up save paths | Replay harness + claim/receipt unit tests |
| 3 | Per-tool wall-clock timeout on every provider path, including when ProgressWatch is attached | S | Implemented for OpenAI-compat, Anthropic, Ollama, BackgroundChain | Async timeout test with a sleeping tool |
| 4 | Clipboard intake on main chat and voice, with full-file persistence above 12k chars | S | Implemented in `clipboard_intake.py` and turn entry points | End-to-end helper tests with a 90-day protocol fixture; Hypothesis over clipboard lengths |
| 5 | Remember user-supplied start dates across turns and pin `[USER PARAMETERS]` | S | Implemented in `user_parameter_memory.py` | Tests for "4th of January", "Start on the 4th", ISO dates |
| 6 | Calendar aliases, `list_calendars` in the unknown-action help text, PARTIAL prefix when created < requested | S | Implemented in `google_workspace_tool.py` | Alias property tests; 1-of-N batch test with a fake connector |
| 7 | After premature-promise retries are exhausted, rewrite the leftover promise to an honest incomplete notice | S | Implemented on the OpenAI-compat follow-up path and on Anthropic/Ollama save | Existing Benchmark #3 phrases plus rewrite tests |
| 8 | Side-effect tools return receipts (Telegram message id / file id) instead of queue acknowledgements | M | Partial. Voice notes now ack (`85f245a6`). File/message sends still return queue acknowledgements, classified here as `queued`. | Follow-up: fake Telegram worker returns ids for file send; claim "Sent" only after receipt |
| 9 | File-identity check for `send_file_to_telegram` (requested path vs uploaded path) | M | Deferred | Follow-up: property test that the queued path equals the requested path |
| 10 | Jira staging receipt (issue key + staged flag) before announcing STK-10 | M | Deferred | Follow-up: fake Jira client; announcement blocked without stage receipt |
| 11 | Cancelled-turn reply fencing so a cancelled Telegram turn cannot store an unrelated reply | M | Deferred | Follow-up: cancel mid-generation and assert no assistant persist |
| 12 | Live-lookup offering when `web_search` is missing from the frozen tool set | S | Largely landed in `6e94badf` / live-lookup tests | Keep `tests/core/agent/test_live_lookup_tools.py` |
| 13 | Invariant harness over recorded turn events | S | Implemented as `replay_turn_events` | Replay of the 1 Jan batch-promise turn and the 29 Dec 401 turn |
| 14 | Watcher-readable claim/receipt audit log | S | Implemented; default path `~/.decisions/logs/claim_receipt_audit.jsonl`, override `DECISIONS_CLAIM_AUDIT_PATH` | Test writes to a temp path and reads the mismatch record |
| 15 | Escalate bulk/long main-chat jobs off Flash onto a durable runner that uses the configured high tier and reports requested-vs-completed | M | Implemented in `bulk_job_escalation.py`, hooked from `process_chat_input` and premature-promise stops | Main-chat entry tests, including the 942-event calendar case |

## 1 Jan chat 2565 worked example

Already landed before this slice:

- `b049dd1f`: clipboard fast-action deferral, clarification replies keep tools, `list_calendars`, prompt guard against re-asking clipboard questions.
- `c599d805`: `events_file` on the Google Workspace tool, chunked/parallel batch create.
- `6d2e4ee2`: Benchmark #3 tests for events_file and premature-promise detection; OpenAI-compat retry when the model says "Let me push all 13 week batches."
- `85f245a6`: Telegram voice notes wait for a delivery ack and stay off the remote empty-text worker.

Still fragile, and covered here:

- Main chat never injected clipboard text, so "It's in my clipboard" after the fast-action deferral still depended on the model calling `clipboard_action`.
- Voice injection truncated at 4000 characters, which can drop a 90-day protocol.
- Nothing persisted the start date the owner already gave.
- Batch output could report `created 1, failed 0, input rows 942` without a PARTIAL marker, and the audit classifier treated that as completed.
- Premature-promise retry could still save the promise after two failed continuations.
- `list_calendars` worked, but the unknown-action help text omitted it, and aliases such as `list_calendar` were missing.

## Remaining risk (still able to report false success)

- `distr/core/agent/tools/integrations/send_file_to_telegram.py` returns `Found and sending ...` after queueing and can still pick a searched file that is not the requested path. This slice classifies that as `queued` and rewrites a bare "Sent."
- `distr/app/events_telegram_mixin.py` still has remote-worker empty-text handling; PR `#10` stopped voice notes from taking that path, but other empty-text events can still no-op.
- Voice-note success text still has no Telegram `message_id` in the tool result, even after the ack. The ack is the receipt; a structured id would be stronger.
- Jira/kanban announcement paths can still speak a staging step without a stage receipt (`distr/core/kanban/jira_intake.py`, ticket tools).
- Cancelled Telegram generation can still persist a fallback (`providers/ollama.py` CancelledError handler; `openai_compat.py` cancelled branch).
- Python cannot kill a timed-out worker thread. The turn reports timeout, but the scan may continue in the background.
- Live lookup still depends on `web_search` actually being offered (`distr/core/agent/tool_intents.py`, `action_claim_guard.lookup_tool_available`). If the tool is absent, the guard stays silent.
- Claim rewrite is regex-based. A novel phrasing of false success can still slip through until receipts are structured rather than parsed from prose.

## Main-chat Flash escalation

Main chat keeps OpenRouter `deepseek/deepseek-v4.1-flash` for conversation and routing. When a request is a bulk calendar/protocol job, a premature-promise stop, or a long tool loop, `process_chat_input` hands the work to `bulk_job_escalation` instead of asking Flash to finish 13 weekly batches inline.

The durable runner is a chat-local job, not a Development workflow: calendar batches are mutations, not coding tickets. It reads the configured `project_cli_high_*` route (currently Antigravity / Google `gemini-4-neon-medium` on Paul's machine), carries remembered user parameters such as the start date, executes `create_calendar_events_batch` against the prepared `events_file`, and writes a requested-vs-completed receipt back to the chat. If the high-tier backend is a CLI rather than a chat-completions model, the mutation tools still run; the high-tier label is recorded on the receipt.

## Assessment of current running posture

The system already had useful pieces: error-prefix classification, zero-tool claim guards, live-lookup guards, calendar batch coverage helpers, and a premature-promise retry. Those pieces did not form a closed loop. Completion was inferred from "the Python function returned", delivery was inferred from "the event was queued", and long tools were inferred safe because a 30-minute turn watch existed. The 1 Jan calendar incident shows the same pattern at workflow scale: intake, action names, remembered parameters, batch receipts, and stop conditions each failed independently, and the spoken reply papered over the gap.

The first defenses close the audit lie (`Error building` / HTTP 401 / 1 of 942), restore per-tool timeouts, put clipboard and start-date evidence into main chat, and refuse unbacked "Sent"/"Done" claims. They do not yet make every side-effecting tool return a structured receipt. That is the next contract change.
