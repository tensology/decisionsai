"""Redact secrets and personal data before anything is filed (on by default)."""

from distr.core.secret_redaction import redact_stop_report


def redact(text: str, *, enabled: bool = True) -> str:
    return redact_stop_report(text, personal_data=True) if enabled and text else text or ""
