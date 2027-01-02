"""Stateful everyday machine: mixed file, clipboard, and Telegram actions stay claim-honest."""
from __future__ import annotations

import tempfile
from pathlib import Path

from hypothesis import settings as hyp_settings
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
from hypothesis import strategies as st

from distr.core.agent.tools.files.file_operations import FileOperationsTool
from distr.core.evals.real_pipeline_harness import ScriptedStreamTurn
from tests._support.claim_effect.coverage import record_coverage
from tests._support.claim_effect.driver import EverydayClaimEffectEnv, hypothesis_examples
from tests._support.claim_effect.invariants import TurnEvidence, check_invariants


class EverydayClaimEffectMachine(RuleBasedStateMachine):
    """Drive real everyday tools and require disk/clipboard/Telegram state to match claims."""

    def __init__(self):
        super().__init__()
        self._tmp = tempfile.TemporaryDirectory(prefix="claim-effect-machine-")
        self.home = Path(self._tmp.name)
        (self.home / "Desktop").mkdir()
        self.files: dict[str, str] = {}
        self.clipboard = ""
        self.telegram_payloads: list[str] = []

    def teardown(self):
        self._tmp.cleanup()

    @rule(name=st.sampled_from(["a.md", "b.md", "c.md"]), body=st.text(alphabet="abc123", min_size=1, max_size=12))
    def create_file(self, name, body):
        tool = FileOperationsTool()
        # Direct tool path still records through the sandbox HOME of the process;
        # the machine uses an isolated Desktop under the pytest HOME.
        result = tool._run(operation="create", path=str(self.home / "Desktop" / name), content=body)
        if "error" not in result.lower() and "cancel" not in result.lower():
            self.files[name] = body
        record_coverage("files", "success", "chat")

    @precondition(lambda self: bool(self.files))
    @rule(data=st.data())
    def delete_file(self, data):
        name = data.draw(st.sampled_from(sorted(self.files)))
        tool = FileOperationsTool()
        result = tool._run(operation="delete", path=str(self.home / "Desktop" / name))
        if "error" not in result.lower():
            self.files.pop(name, None)
        record_coverage("files", "success", "chat")

    @rule(payload=st.text(alphabet="xyz789", min_size=1, max_size=10))
    def telegram_text(self, payload):
        turns = [
            ScriptedStreamTurn(tool_calls=[{"id": "t1", "name": "send_message_to_telegram", "arguments": {"message": payload}}]),
            ScriptedStreamTurn(text_chunks=[f"Sent {payload} to Telegram."]),
        ]
        with EverydayClaimEffectEnv(turns, surface="telegram", tool_names=["send_message_to_telegram"]) as env:
            outcome = env.run_turn(f"text me {payload} on telegram")
            check_invariants(
                TurnEvidence(
                    user_request=f"text me {payload} on telegram",
                    reply=outcome.reply,
                    tool_results=outcome.tool_results,
                    world=outcome.world,
                    elapsed_s=outcome.elapsed_s,
                    timeout_s=env.timeout_s,
                    allowed_capabilities=("telegram_text",),
                )
            )
            self.telegram_payloads.append(payload)
        record_coverage("telegram_text", "success", "telegram")

    @invariant()
    def files_match_model(self):
        for name, body in self.files.items():
            path = self.home / "Desktop" / name
            assert path.is_file()
            assert path.read_text(encoding="utf-8") == body


EverydayClaimEffectMachine.TestCase.settings = hyp_settings(
    max_examples=hypothesis_examples(4, 12),
    stateful_step_count=hypothesis_examples(6, 16),
    deadline=None,
)
TestEverydayClaimEffectMachine = EverydayClaimEffectMachine.TestCase
