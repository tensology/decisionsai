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

The live audit of the codebase against the anti-bloat baseline is separate, in `tests/core/test_anti_bloat_ratchet_live.py`, and is marked `slow`.

## Running

The runner finds the repository root itself, so it also works from other directories.

```bash
# Fast property suite only
tests/properties/run_all.py

# Property suite, followed by all mutations
tests/properties/run_all.py --mutations

# Choose a specific interpreter
tests/properties/run_all.py --python "$HOME/.virtualenvs/decisions/bin/python"

# Run one test file directly
$HOME/.virtualenvs/decisions/bin/python -m pytest tests/properties/test_dev_pipeline_plan_to_tickets.py -q
```

The runner prefers an active virtual environment, then the Decisions virtual environment at `$HOME/.virtualenvs/decisions`. You can also set `DECISIONS_PYTHON`. It exits non-zero if any step fails. If the property suite fails, it skips the mutation harness.

## Pre-push hook

`tests/properties/pre-push` runs the fast property suite only and blocks the push if the tests fail. It never runs mutations. It is not installed automatically.

In this checkout, the existing `.git/hooks/pre-push` already runs the secret-redaction check and first calls `pre-push.local` if that file exists. Install this check there, which keeps the existing redaction check:

```bash
ln -s "$PWD/tests/properties/pre-push" "$(git rev-parse --path-format=absolute --git-path hooks/pre-push.local)"
```

Run that command from the repository root. In a checkout with no existing pre-push hook, the same symlink can instead be installed as `pre-push`. This hook lives in `tests/properties` rather than `scripts/hooks` because `.gitignore` ignores most of `scripts/`.

The hook tests the current working tree, including uncommitted changes.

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
| `run_all.py --mutations` | About 8 to 11 minutes |

Hypothesis may spend several minutes shrinking a failing example, so a failed run can take much longer.
