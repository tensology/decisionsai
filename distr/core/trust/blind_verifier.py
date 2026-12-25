"""Blind Adversarial Verifier (Stage F1 - Trust Axis).

Evaluates a candidate patch from a completely independent, read-only perspective:
it receives ONLY the original client request, the locked AcceptanceContract,
the git diff, and raw verification output (never the author's reasoning).
A ticket can only advance to QA if the blind verifier returns verdict='unbroken'.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Callable

from distr.core.work_intake.acceptance_compiler import AcceptanceContract

_SECRET_LEAK_RE = re.compile(
    r"(?:sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|-----BEGIN (?:RSA|EC|OPENSSH) PRIVATE KEY-----|"
    r"ghp_[A-Za-z0-9]{30,})",
)
_DEBUG_LEFTOVER_RE = re.compile(r"^\+.*\b(?:pdb\.set_trace|breakpoint\(\)|console\.log\(['\"]DEBUG)", re.M)
_TEST_SKIP_RE = re.compile(r"^\+.*(?:@pytest\.mark\.skip|unittest\.skip|xit\(|test\.skip\()", re.M)
_DIFF_FILE_RE = re.compile(r"^\+\+\+\s+b/(.+)$", re.M)


def verify_patch_blindly(
    *,
    original_request: str,
    contract: AcceptanceContract,
    git_diff: str,
    test_passed: bool,
    audit_only: bool = False,
    adversarial_probe: Callable[[dict[str, Any]], list[str]] | None = None,
) -> dict[str, Any]:
    """Run blind adversarial verification on a diff without author chain-of-thought."""
    findings: list[str] = []
    diff_text = str(git_diff or "")
    touched_files = _DIFF_FILE_RE.findall(diff_text)

    if contract.needs_clarification:
        findings.append("Acceptance contract still requires owner clarification before verification.")

    if audit_only and touched_files:
        findings.append(f"Audit-only contract violated: modified files {', '.join(touched_files[:5])}.")

    if not audit_only and not test_passed:
        findings.append("Required test/verification suite did not pass.")

    for path in touched_files:
        norm = path.strip()
        for forbidden in contract.forbidden_paths:
            f_clean = forbidden.strip().rstrip("/")
            if f_clean and (norm == f_clean or norm.startswith(f_clean + "/") or f_clean in norm):
                findings.append(f"Forbidden path touched: {norm} (matches {forbidden!r}).")

    if _SECRET_LEAK_RE.search(diff_text):
        findings.append("Potential secret or private key detected in added diff lines.")

    if _DEBUG_LEFTOVER_RE.search(diff_text):
        findings.append("Debug breakpoint or DEBUG console log left in diff.")

    if _TEST_SKIP_RE.search(diff_text):
        findings.append("Added test skip detected (blind verifier rejects skipped tests).")

    if callable(adversarial_probe):
        extra = adversarial_probe(
            {
                "original_request": str(original_request or ""),
                "contract": contract.as_dict(),
                "touched_files": touched_files,
                "git_diff": diff_text,
            }
        )
        for item in extra or ():
            if str(item).strip():
                findings.append(str(item).strip())

    verdict = "unbroken" if not findings else "broken"
    evidence_hash = hashlib.sha256(
        f"{contract.contract_hash}:{verdict}:{len(findings)}:{diff_text}".encode("utf-8")
    ).hexdigest()[:16]

    return {
        "verdict": verdict,
        "approved_for_qa": verdict == "unbroken",
        "findings": findings,
        "touched_files": touched_files,
        "contract_hash": contract.contract_hash,
        "evidence_hash": evidence_hash,
    }
