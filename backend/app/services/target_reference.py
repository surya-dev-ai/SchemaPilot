"""Opaque production target-reference validation (no database I/O)."""

from __future__ import annotations

import re

from app.core.config import Settings

TARGET_REFERENCE_PATTERN = re.compile(r"^target_[a-z0-9_-]{16,120}$")


class TargetReferenceError(Exception):
    """Safe registration error without echoing secrets or connection strings."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def is_valid_target_reference(value: str | None) -> bool:
    return bool(isinstance(value, str) and TARGET_REFERENCE_PATTERN.fullmatch(value))


def require_registered_target_reference(settings: Settings) -> str:
    """Return the configured opaque target reference or raise.

    Operators set ``SCHEMAPILOT_TARGET_EXECUTION_TARGET_REFERENCE`` to a unique
    opaque id. This helper does not enable execution and does not open a database.
    """

    reference = settings.target_execution_target_reference
    if not isinstance(reference, str) or not reference.strip():
        raise TargetReferenceError("target_reference_not_registered")
    if not TARGET_REFERENCE_PATTERN.fullmatch(reference):
        raise TargetReferenceError("target_reference_invalid")
    return reference
