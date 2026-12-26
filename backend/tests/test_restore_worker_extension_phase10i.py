"""Unit regression tests (no PostgreSQL) for restore-worker plpgsql handling."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from app.services import restore_worker_service as worker

INIT_SQL = Path(__file__).resolve().parents[2] / "docker" / "phase10i" / "restore-init.sql"


def test_restore_init_does_not_modify_template_databases_or_drop_plpgsql() -> None:
    sql = INIT_SQL.read_text(encoding="utf-8").lower()
    assert "template0" not in sql
    assert "template1" not in sql
    assert "drop extension" not in sql
    assert "superuser" in sql and "nosuperuser" in sql  # role stays non-superuser
    assert "scram-sha-256" in sql


def _capture_ownership_sql(monkeypatch: pytest.MonkeyPatch, result: dict) -> str:
    captured: list[str] = []

    def fake_psql(database: str, sql: str) -> str:
        captured.append(sql)
        return json.dumps(result)

    monkeypatch.setattr(worker, "_restore_psql", fake_psql)
    worker._assert_restore_object_ownership("sp_restore_x")
    return captured[0]


def _good(**overrides: object) -> dict:
    values = {
        "database_name": "sp_restore_x",
        "restore_role": worker.RESTORE_ROLE,
        "application_schema_count": 2,
        "plpgsql_count": 1,
        "unexpected_owner_count": 0,
        "unexpected_grant_count": 0,
        "unexpected_database_grant_count": 0,
    }
    values.update(overrides)
    return values


def test_ownership_check_exempts_only_plpgsql_1_0_in_pg_catalog(monkeypatch) -> None:
    sql = _capture_ownership_sql(monkeypatch, _good())
    assert "e.extname = 'plpgsql'" in sql
    assert "e.extversion = '1.0'" in sql
    assert "'pg_catalog'::regnamespace" in sql
    assert f"IN ('{worker.BOOTSTRAP_ROLE}', '{worker.RESTORE_ROLE}')" in sql


@pytest.mark.parametrize(
    "bad",
    [
        {"plpgsql_count": 0},
        {"plpgsql_count": 2},
        {"unexpected_owner_count": 1},
        {"unexpected_grant_count": 1},
        {"unexpected_database_grant_count": 1},
        {"application_schema_count": 1},
    ],
)
def test_ownership_check_fails_closed(monkeypatch, bad: dict) -> None:
    with pytest.raises(RuntimeError, match="verification failed"):
        _capture_ownership_sql(monkeypatch, _good(**bad))


def test_only_plpgsql_1_0_is_permitted_extension(monkeypatch) -> None:
    available = {"plpgsql": {"1.0": True}, "pg_trgm": {"1.6": True}}
    monkeypatch.setattr(worker, "_bootstrap_psql", lambda db, sql: json.dumps(available))
    assert worker.check_permitted_extensions([{"name": "plpgsql", "version": "1.0"}]) is True
    assert worker.check_permitted_extensions([{"name": "pg_trgm", "version": "1.6"}]) is False
    assert worker.check_permitted_extensions([{"name": "plpgsql", "version": "2.0"}]) is False
