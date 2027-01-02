# Property tests

These tests use Hypothesis to generate inputs and sequences of actions, then check that Decisions keeps its behavioral guarantees. They run against isolated temporary databases and workspaces, with model providers faked.

## Coverage

| File | What it checks |
|---|---|
| `test_anti_bloat_ratchet.py` | The anti-bloat ratchet allows improvements and rejects regressions. |
| `test_budget_and_billing_machine.py` | Billing-wall detection, provider failover, and progress timers. |
| `test_crash_recovery_and_response_machine.py` | Crash recovery, corrupted packets, and responses that must not claim false completion. |
| `test_dev_pipeline_plan_to_tickets.py` | Plans become tickets idempotently, every requirement maps to a ticket, dependencies stay acyclic, merges preserve ownership and links, and malformed plans leave no orphan tickets. |
| `test_dev_pipeline_chunking_and_lanes_machine.py` | Chunk scheduling, dependencies, non-overlapping parallel work, routing, retries, leases, and lane history. |
| `test_dev_pipeline_threads_swarms_e2e_machine.py` | The full path from plan to tickets, chunks, swarms, lanes, and closeout; artifact retention, lock cleanup, and sub-agent lifecycle. |
| `test_everyday_context_and_loop_guard_machine.py` | Conversation context integrity and repeated or unproductive tool-call loops. |
| `test_everyday_dst_chaos.py` | Seeded deterministic chaos simulation and execution of the everyday replay corpus. |
| `test_queue_and_panel_chaos_machine.py` | Cross-process request queue and desktop panel under bursts, completion, and archiving. |
| `test_real_llm_pipeline_fuzzer.py` | The real LLM response pipeline, including malformed tool calls and UI state. |
| `test_retry_and_checkpoint_machine.py` | Retry handoff checkpoints. |
| `test_sandbox_and_readonly_machine.py` | Sandbox path containment and removal of write tools in read-only mode. |
| `test_ssot_drift_and_lifecycle_machine.py` | Consistency between modules and lifecycle of missing cards. |
| `test_stt_and_image_context_properties.py` | Speech transcription hallucinations and freshness of image context. |
| `test_telegram_everyday_properties.py` | Telegram directions, maps, and local file lookup. |
| `test_tool_policy_and_file_ops_properties.py` | Tool execution policy and everyday file operations. |
| `test_tool_wiring_images_and_errors.py` | Tool loader wiring, turn-attached images, and correct error reporting. |
| `test_false_success_properties.py` | False-success classification, calendar aliases, clipboard intake, and claim vs receipt mismatches. |
| `test_claim_effect_*.py` | Everyday claim-versus-effect harness: recording fakes, real tool-loop turns, invariants, metamorphic splits, and a per-capability coverage matrix. Development-cycle tools are excluded. |
| `test_claim_effect_model_tier_fallback.py` | A 404 / model-not-found on a tier falls back to the next working tier and never a blank route. |
| `test_claim_effect_g1_evidence_packet.py` | G1 passes with a complete run evidence packet and blocks without one; protected tickets are not bypassed. |
| `test_claim_effect_worktree_merge.py` | No workflow run reaches completed while its worktree stays unmerged. |
| `test_claim_effect_development_transport.py` | Development CLI tiers, including Antigravity, use cli_harness; agy model ids never go to the Gemini API. |
| `test_tool_context_status_and_work_ops.py` | Injected tool-context kwargs, get_project_status free-text inputs, status-versus-flight routing, reconciled work_ops in-flight views, and live-versus-stale project summaries. Pre-push uses a small Hypothesis budget; nightly raises it. |
| `test_stale_owner_reconcile.py` | Development running badges require a live owner, the chat 580 stuck `development.execution` shape is interrupted after restart, and the reconciler is idempotent and never dispatches work. |
| `test_resume_recovery.py` | Resume eligibility (gate, attempt cap, 6h window), quit leaves workflow runs resumable, crash resumes a thread once, and a swarm reruns only unfinished children. |

The live audit of the codebase against the anti-bloat baseline is separate, in `tests/core/test_anti_bloat_ratchet_live.py`, and is marked `slow`.

## Running

The canonical entry point is `scripts/run_properties.py`. It runs `tests/properties/`, the Plan 30 pipeline test modules, and the live anti-bloat ratchet (`tests/core/test_anti_bloat_ratchet_live.py`) in offline mode. It exits non-zero on test failures, empty selection, or collection errors.

```bash
# Everyday claim-versus-effect suite (pre-push profile)
scripts/run_claim_effect.py

# Longer nightly claim-versus-effect profile
scripts/run_claim_effect.py --profile nightly

# Property/pipeline/ratchet suite
scripts/run_properties.py

# Suite, followed by the mutation harness
scripts/run_properties.py --mutate

# Run one test file directly
$HOME/.virtualenvs/decisions/bin/python -m pytest tests/properties/test_dev_pipeline_plan_to_tickets.py -q
```

The runner defaults to `/Users/paul/.virtualenvs/decisions/bin/python` (override with `--python` or `DECISIONS_PYTHON`). It removes live provider credentials and points the API base at a discard port so no live API path is reachable. `tests/properties/run_all.py` remains available for the property suite alone.

## Pre-push hook

`.git/hooks/pre-push.local` calls `scripts/run_properties.py` and blocks the push if the tests fail. It chains behind the existing `.git/hooks/pre-push` secret-redaction hook, which calls `pre-push.local` first when it is executable. The existing `pre-push` hook is never modified.

Install it from the repository root by creating `.git/hooks/pre-push.local` as an executable script that resolves `root="$(git rev-parse --show-toplevel)"`, forwards stdin, and runs `PYTHONDONTWRITEBYTECODE=1 "$root/scripts/run_properties.py"` (using `python` from `$VIRTUAL_ENV` or `/Users/paul/.virtualenvs/decisions/bin/python`). The hook tests the current working tree, including uncommitted changes, and never runs mutations.

## Flake check

Run the suite three times consecutively and confirm all three exit 0 with the same collected count (83):

```bash
for i in 1 2 3; do scripts/run_properties.py || echo "run $i failed"; done
```

## Mutation testing

`mutation/mutations.json` lists deliberate code changes. `mutation/run_mutations.py` creates a detached Git worktree outside the repository, copies in the current working-tree changes, and first runs the targeted tests without mutations. It then applies each mutation in turn and removes the worktree when finished.

- `CAUGHT`: the targeted tests failed, as expected.
- `SURVIVED`: the targeted tests still passed.
- `ERROR`: the mutation could not be applied or the test run timed out.

The harness exits non-zero if any mutation survives or errors, or if the baseline tests fail.

Run a single mutation:

```bash
$HOME/.virtualenvs/decisions/bin/python tests/properties/mutation/run_mutations.py --only S2B-M1
```

Repeat `--only` to run several. Use `--timeout SECONDS` to change the per-test-run limit (default 420 seconds).

### Adding a mutation

Append an object to the `mutations` array in `mutation/mutations.json`:

```json
{
  "id": "S2B-M6",
  "slice": "2B",
  "file": "distr/core/workflow/chunk_scheduler.py",
  "find": "exact existing text",
  "replace": "text that breaks the behavior",
  "tests": [
    "tests/properties/test_dev_pipeline_chunking_and_lanes_machine.py"
  ]
}
```

- `id` must be unique. `slice` labels the group the mutation belongs to.
- `file` is relative to the repository root.
- `find` and `replace` are exact text. By default every occurrence is replaced. Add `"count": 1` to replace only the first occurrence.
- Optional `append` adds text to the end of the file, for example to replace a function with a stub.
- `tests` contains pytest files or node IDs that should fail when the behavior is broken.

Run the new mutation by itself with `--only` and confirm it is `CAUGHT`.

## Typical runtimes

| Run | Typical time |
|---|---|
| Property suite, also used by the pre-push hook | 30 to 45 seconds for 69 tests |
| Mutation harness, 25 mutations including its baseline | 7 to 8 minutes, sometimes 10 under heavy load |
| `scripts/run_properties.py --mutate` | About 8 to 11 minutes |

Hypothesis may spend several minutes shrinking a failing example, so a failed run can take much longer.
