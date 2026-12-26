"""Phase 10K ownership-model unit tests (no persistent target I/O)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from app.services import target_execution_ownership as ownership

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
OWNERSHIP_SQL = REPO_ROOT / "docker" / "target" / "10k_bookstore_execution_ownership_v1.sql"


def test_ownership_script_is_versioned_and_outside_target_init() -> None:
    assert OWNERSHIP_SQL.is_file(), "Phase 10K ownership SQL script is missing."
    assert OWNERSHIP_SQL.parent == REPO_ROOT / "docker" / "target"
    assert OWNERSHIP_SQL.parent != REPO_ROOT / "docker" / "target" / "init"
    assert ownership.ownership_script_path(REPO_ROOT) == OWNERSHIP_SQL


def test_ownership_script_documents_opt_in_and_persistent_target_refusal() -> None:
    source = OWNERSHIP_SQL.read_text(encoding="utf-8")
    folded = source.casefold()
    assert "opt-in" in folded
    assert "schemapilot_phase10i" in folded
    assert "schemapilot_target" in folded
    assert "never apply" in folded
    assert "schemapilot_execution_owner" in folded
    assert "alter schema bookstore owner to schemapilot_execution_owner" in folded
    assert "alter table bookstore." in folded
    assert "alter sequence bookstore." in folded
    # Guard must refuse non-disposable and persistent names.
    assert "current_database() = 'schemapilot_target'" in source
    assert "^schemapilot_phase10i" in source
    assert "CREATE ROLE schemapilot_execution_owner" in source


def test_required_bookstore_ownership_describes_10h_surface() -> None:
    requirement = ownership.required_bookstore_ownership()
    assert requirement.schema_name == "bookstore"
    assert requirement.owner_role == "schemapilot_execution_owner"
    assert requirement.relation_kinds == ("r", "p", "S")
    assert requirement.disposable_database_prefix == "schemapilot_phase10i"
    assert requirement.ownership_script_filename == "10k_bookstore_execution_ownership_v1.sql"
    assert requirement.persistent_target_database == "schemapilot_target"


def test_is_disposable_ownership_database() -> None:
    assert ownership.is_disposable_ownership_database("schemapilot_phase10i")
    assert ownership.is_disposable_ownership_database("schemapilot_phase10i_live")
    assert not ownership.is_disposable_ownership_database("schemapilot_target")
    assert not ownership.is_disposable_ownership_database("bookstore")
    assert not ownership.is_disposable_ownership_database("")


def test_readiness_sql_is_select_only() -> None:
    folded = ownership.BOOKSTORE_OWNERSHIP_READINESS_SQL.casefold()
    assert "select" in folded
    assert "alter " not in folded
    assert "update " not in folded
    assert "insert " not in folded
    assert "delete " not in folded
    assert "drop " not in folded
    assert "grant " not in folded
    assert "revoke " not in folded


def _ready_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "database_name": "schemapilot_phase10i",
        "owner_role_exists": True,
        "schema_exists": True,
        "schema_owner": "schemapilot_execution_owner",
        "relation_count": 3,
        "unexpected_owner_count": 0,
    }
    row.update(overrides)
    return row


def _mock_connection(row: dict[str, Any]) -> MagicMock:
    connection = MagicMock()
    result = MagicMock()
    result.mappings.return_value.one.return_value = row
    connection.execute.return_value = result
    return connection


def test_assert_bookstore_owned_by_execution_owner_passes_when_ready() -> None:
    connection = _mock_connection(_ready_row())
    ownership.assert_bookstore_owned_by_execution_owner(connection)
    connection.execute.assert_called_once()
    sql_text = str(connection.execute.call_args.args[0])
    assert "pg_catalog.pg_namespace" in sql_text.casefold() or "pg_namespace" in sql_text.casefold()


def test_assert_fails_when_owner_role_missing() -> None:
    connection = _mock_connection(_ready_row(owner_role_exists=False))
    with pytest.raises(RuntimeError, match="role .* is missing"):
        ownership.assert_bookstore_owned_by_execution_owner(connection)


def test_assert_fails_when_schema_missing() -> None:
    connection = _mock_connection(_ready_row(schema_exists=False, schema_owner=None))
    with pytest.raises(RuntimeError, match="schema .* is missing"):
        ownership.assert_bookstore_owned_by_execution_owner(connection)


def test_assert_fails_when_schema_owner_wrong() -> None:
    connection = _mock_connection(_ready_row(schema_owner="schemapilot_target_bootstrap"))
    with pytest.raises(RuntimeError, match="owned by 'schemapilot_target_bootstrap'"):
        ownership.assert_bookstore_owned_by_execution_owner(connection)


def test_assert_fails_when_relation_owners_wrong() -> None:
    connection = _mock_connection(_ready_row(unexpected_owner_count=2))
    with pytest.raises(RuntimeError, match="2 bookstore relation"):
        ownership.assert_bookstore_owned_by_execution_owner(connection)


def test_evaluate_readiness_none_is_not_checked() -> None:
    result = ownership.evaluate_bookstore_ownership_readiness(None)
    assert result.status == "not_checked"
    assert result.detail is not None
    assert "does not open a target connection" in result.detail


def test_evaluate_readiness_ready_from_row() -> None:
    result = ownership.evaluate_bookstore_ownership_readiness(_ready_row())
    assert result.status == "ready"
    assert result.detail is None
    assert result.database_name == "schemapilot_phase10i"
    assert result.unexpected_owner_count == 0


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"owner_role_exists": False}, "role"),
        ({"schema_exists": False, "schema_owner": None}, "schema"),
        ({"schema_owner": "other_role"}, "owned by"),
        ({"unexpected_owner_count": 3}, "3 bookstore relation"),
    ],
)
def test_evaluate_readiness_not_ready_from_row(
    overrides: dict[str, Any], fragment: str
) -> None:
    result = ownership.evaluate_bookstore_ownership_readiness(_ready_row(**overrides))
    assert result.status == "not_ready"
    assert result.detail is not None
    assert fragment in result.detail.casefold() or fragment in result.detail


def test_inspect_bookstore_ownership_readiness_uses_select_only_query() -> None:
    connection = _mock_connection(_ready_row())
    result = ownership.inspect_bookstore_ownership_readiness(connection)
    assert result.status == "ready"
    connection.execute.assert_called_once()
    sql_text = str(connection.execute.call_args.args[0]).casefold()
    assert "select" in sql_text
    assert "alter " not in sql_text
