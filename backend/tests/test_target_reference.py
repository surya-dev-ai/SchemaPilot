"""Opaque target-reference registration unit tests."""

from __future__ import annotations

import pytest
from app.core.config import Settings
from app.services.target_reference import (
    TargetReferenceError,
    is_valid_target_reference,
    require_registered_target_reference,
)


def test_is_valid_target_reference_accepts_opaque_ids() -> None:
    assert is_valid_target_reference("target_" + ("a" * 16))
    assert is_valid_target_reference("target_prod-bookstore_01")


def test_is_valid_target_reference_rejects_short_or_malformed() -> None:
    assert not is_valid_target_reference(None)
    assert not is_valid_target_reference("")
    assert not is_valid_target_reference("target_short")
    assert not is_valid_target_reference("TARGET_abcdefghijklmnop")
    assert not is_valid_target_reference("bookstore-demo")


def test_require_registered_target_reference_returns_configured_value() -> None:
    reference = "target_" + ("b" * 20)
    settings = Settings(target_execution_target_reference=reference)
    assert require_registered_target_reference(settings) == reference


def test_require_registered_target_reference_missing() -> None:
    settings = Settings(target_execution_target_reference=None)
    with pytest.raises(TargetReferenceError) as exc:
        require_registered_target_reference(settings)
    assert exc.value.code == "target_reference_not_registered"


def test_require_registered_target_reference_invalid() -> None:
    settings = Settings(target_execution_target_reference="not-a-target-ref")
    with pytest.raises(TargetReferenceError) as exc:
        require_registered_target_reference(settings)
    assert exc.value.code == "target_reference_invalid"
