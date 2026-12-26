"""Phase 10I isolated PostgreSQL contract tests for atomic execution."""

from __future__ import annotations

import concurrent.futures
import json
import os
import threading
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import DBAPIError

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
LEDGER_SQL = REPO_ROOT / "docker" / "target" / "10g_execution_ledger_v1.sql"
EXECUTION_SQL = REPO_ROOT / "docker" / "target" / "10h_restricted_execution_v1.sql"
ORCHESTRATION_SQL = REPO_ROOT / "docker" / "target" / "10i_atomic_execution_v1.sql"
DATABASE_URL_ENV = "SCHEMAPILOT_PHASE10I_TEST_DATABASE_URL"
DATABASE_PORT_ENV = "SCHEMAPILOT_PHASE10I_TEST_PORT"
EXPECTED_DATABASE = "schemapilot_phase10i"
ORCHESTRATION = "schemapilot_execution.execute_approved_migration"


def test_phase10i_provisioning_is_versioned_and_separate_from_target_init() -> None:
    assert ORCHESTRATION_SQL.is_file(), "Phase 10I atomic orchestration SQL is missing."
    assert ORCHESTRATION_SQL.parent == REPO_ROOT / "docker" / "target"
    assert ORCHESTRATION_SQL.parent != REPO_ROOT / "docker" / "target" / "init"
    source = ORCHESTRATION_SQL.read_text(encoding="utf-8").casefold()
    assert "security definer" in source
    assert "execute_migration_operations" in source
    assert "execution_ledger" in source
    assert "schemapilot_execution_owner" in source


def _database_url() -> str:
    value = os.environ.get(DATABASE_URL_ENV)
    if not value:
        pytest.skip(f"Set {DATABASE_URL_ENV} for the isolated Phase 10I PostgreSQL tests.")
    parsed = make_url(value)
    expected_port = os.environ.get(DATABASE_PORT_ENV)
    if not expected_port:
        pytest.skip(f"Set {DATABASE_PORT_ENV} to the assigned isolated target port.")
    assert parsed.drivername == "postgresql+psycopg"
    assert parsed.host == "127.0.0.1"
    assert parsed.port == int(expected_port)
    assert parsed.database == EXPECTED_DATABASE
    return value


def _apply_script(connection: Any, path: Path) -> None:
    raw = connection.connection.driver_connection
    raw.execute(path.read_text(encoding="utf-8"), prepare=False)
    raw.commit()


@pytest.fixture(scope="module")
def execution_engine() -> Engine:
    engine = create_engine(_database_url(), pool_pre_ping=True, echo=False, hide_parameters=True)
    try:
        with engine.connect() as connection:
            database, version = connection.execute(
                text("SELECT current_database(), current_setting('server_version')")
            ).one()
            assert database == EXPECTED_DATABASE
            assert version.startswith("16."), "Phase 10I requires PostgreSQL 16."
            connection.commit()
            _apply_script(connection, LEDGER_SQL)
            _apply_script(connection, EXECUTION_SQL)
            connection.execute(text("CREATE SCHEMA IF NOT EXISTS bookstore"))
            connection.execute(
                text("ALTER SCHEMA bookstore OWNER TO schemapilot_execution_owner")
            )
            connection.execute(text("SET LOCAL ROLE schemapilot_execution_owner"))
            connection.execute(
                text("CREATE TABLE IF NOT EXISTS bookstore.phase10i_owned_probe (id integer)")
            )
            connection.execute(text("RESET ROLE"))
            connection.commit()
            if ORCHESTRATION_SQL.is_file():
                _apply_script(connection, ORCHESTRATION_SQL)
        yield engine
    finally:
        engine.dispose()


def _binding(tag: str, **overrides: object) -> dict[str, str]:
    value = {
        "target_reference": "target_" + uuid.uuid4().hex,
        "workflow_id": f"phase10i-workflow-{tag}-{uuid.uuid4().hex[:8]}",
        "migration_id": f"phase10i_{uuid.uuid4().hex[:16]}",
        "artifact_checksum": "sha256:" + "a" * 64,
        "report_checksum": "sha256:" + "b" * 64,
        "evidence_fingerprint": "sha256:" + "c" * 64,
        "approval_decision_id": f"phase10i-decision-{uuid.uuid4().hex[:8]}",
        "approver_identity": "phase10i-approver@example.test",
        "backup_id": f"phase10i-backup-{uuid.uuid4().hex[:8]}",
        "backup_checksum": "sha256:" + "d" * 64,
        "baseline_schema_fingerprint": "sha256:" + "e" * 64,
        "execution_identity": "phase10i-executor@example.test",
        "postgres_version": "16.15",
    }
    value.update(overrides)
    return value


def _execute(
    connection: Any, operations: object, binding: dict[str, str]
) -> tuple[int, int, str]:
    if not binding.get("_baseline_loaded"):
        binding["baseline_schema_fingerprint"] = str(
            connection.execute(
                text("SELECT schemapilot_execution.execution_schema_fingerprint()")
            ).scalar_one()
        )
        binding["_baseline_loaded"] = "true"
    binding = {key: value for key, value in binding.items() if not key.startswith("_")}
    result = connection.execute(
        text(f"SELECT * FROM {ORCHESTRATION}(CAST(:operations AS jsonb), CAST(:binding AS jsonb))"),
        {"operations": json.dumps(operations), "binding": json.dumps(binding)},
    ).one()
    return (
        int(result.changed_count),
        int(result.ledger_id),
        str(result.resulting_schema_fingerprint),
    )


def test_atomic_orchestrator_applies_ddl_and_appends_bound_ledger_row(
    execution_engine: Engine,
) -> None:
    binding = _binding("commit")
    column = "c_" + uuid.uuid4().hex[:16]
    with execution_engine.begin() as connection:
        connection.execute(text("SET LOCAL ROLE schemapilot_execution_executor"))
        changed, ledger_id, resulting_fingerprint = _execute(
            connection,
            [{"kind": "add_column", "table": "phase10i_owned_probe", "column": column,
              "data_type": "TEXT"}],
            binding,
        )
        assert changed == 1
        assert ledger_id > 0
        assert resulting_fingerprint.startswith("sha256:")
    with execution_engine.connect() as connection:
        assert connection.execute(
            text("SELECT count(*) FROM information_schema.columns WHERE table_schema='bookstore' "
                 "AND table_name='phase10i_owned_probe' AND column_name=:column"),
            {"column": column},
        ).scalar_one() == 1
        assert connection.execute(
            text("SELECT count(*) FROM schemapilot_execution.execution_ledger "
                 "WHERE migration_id=:migration"),
            {"migration": binding["migration_id"]},
        ).scalar_one() == 1


def test_orchestrator_rolls_back_ddl_and_ledger_together(execution_engine: Engine) -> None:
    binding = _binding("rollback")
    column = "r_" + uuid.uuid4().hex[:16]
    with execution_engine.connect() as connection:
        transaction = connection.begin()
        connection.execute(text("SET LOCAL ROLE schemapilot_execution_executor"))
        _execute(
            connection,
            [{"kind": "add_column", "table": "phase10i_owned_probe", "column": column,
              "data_type": "TEXT"}],
            binding,
        )
        transaction.rollback()
    with execution_engine.connect() as connection:
        assert connection.execute(
            text("SELECT count(*) FROM information_schema.columns WHERE table_schema='bookstore' "
                 "AND table_name='phase10i_owned_probe' AND column_name=:column"),
            {"column": column},
        ).scalar_one() == 0
        assert connection.execute(
            text("SELECT count(*) FROM schemapilot_execution.execution_ledger "
                 "WHERE migration_id=:migration"),
            {"migration": binding["migration_id"]},
        ).scalar_one() == 0


def test_duplicate_execution_is_rejected_without_second_ddl(execution_engine: Engine) -> None:
    binding = _binding("duplicate")
    column = "d_" + uuid.uuid4().hex[:16]
    operations = [{"kind": "add_column", "table": "phase10i_owned_probe", "column": column,
                   "data_type": "TEXT"}]
    with execution_engine.begin() as connection:
        connection.execute(text("SET LOCAL ROLE schemapilot_execution_executor"))
        _execute(connection, operations, binding)
    with execution_engine.begin() as connection:
        connection.execute(text("SET LOCAL ROLE schemapilot_execution_executor"))
        with pytest.raises(DBAPIError):
            _execute(connection, operations, binding)


def test_execution_login_cannot_write_ledger_directly(execution_engine: Engine) -> None:
    with execution_engine.begin() as connection:
        connection.execute(text("SET LOCAL ROLE schemapilot_execution_executor"))
        with pytest.raises(DBAPIError):
            connection.execute(
                text("INSERT INTO schemapilot_execution.execution_ledger "
                     "(target_reference, workflow_id, migration_id, artifact_checksum, "
                     "report_checksum, evidence_fingerprint, approval_decision_id, "
                     "approver_identity, backup_id, backup_checksum, baseline_schema_fingerprint, "
                     "resulting_schema_fingerprint, execution_identity, postgres_version, outcome) "
                     "VALUES ('target_0123456789abcdef','w','m',:a,:b,:c,'d','e','f',:d,:e,:f,'g',"
                     "'16','succeeded')"),
                {"a": "sha256:" + "a" * 64, "b": "sha256:" + "b" * 64,
                 "c": "sha256:" + "c" * 64, "d": "sha256:" + "d" * 64,
                 "e": "sha256:" + "e" * 64, "f": "sha256:" + "f" * 64},
            )


def test_execution_login_is_least_privileged_and_cannot_assume_owner(
    execution_engine: Engine,
) -> None:
    with execution_engine.connect() as connection:
        roles = connection.execute(
            text(
                "SELECT rolname, rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, "
                "rolreplication, rolbypassrls FROM pg_catalog.pg_roles WHERE rolname IN "
                "('schemapilot_execution_owner','schemapilot_execution_executor',"
                "'schemapilot_target_execution') ORDER BY rolname"
            )
        ).all()
        memberships = connection.execute(
            text(
                "SELECT granted.rolname FROM pg_catalog.pg_auth_members m "
                "JOIN pg_catalog.pg_roles granted ON granted.oid=m.roleid "
                "JOIN pg_catalog.pg_roles member ON member.oid=m.member "
                "WHERE member.rolname='schemapilot_target_execution'"
            )
        ).scalars().all()
    assert roles == [
        ("schemapilot_execution_executor", False, False, False, False, False, False),
        ("schemapilot_execution_owner", False, False, False, False, False, False),
        ("schemapilot_target_execution", True, False, False, False, False, False),
    ]
    assert memberships == ["schemapilot_execution_executor"]

    connection = execution_engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        connection.exec_driver_sql("SET SESSION AUTHORIZATION schemapilot_target_execution")
        connection.exec_driver_sql("SET ROLE schemapilot_execution_executor")
        assert connection.execute(
            text("SELECT has_function_privilege(current_user, :name, 'EXECUTE')"),
            {"name": f"{ORCHESTRATION}(jsonb,jsonb)"},
        ).scalar_one()
        assert not connection.execute(
            text("SELECT has_function_privilege(current_user, :name, 'EXECUTE')"),
            {"name": "schemapilot_execution.execute_migration_operations(jsonb)"},
        ).scalar_one()
        with pytest.raises(DBAPIError):
            with connection.begin_nested():
                connection.exec_driver_sql("SET ROLE schemapilot_execution_owner")
    finally:
        connection.invalidate()
        connection.close()


def test_changed_baseline_blocks_operation_and_ledger(execution_engine: Engine) -> None:
    binding = _binding("stale")
    binding["baseline_schema_fingerprint"] = "sha256:" + "0" * 64
    binding["_baseline_loaded"] = "true"
    column = "s_" + uuid.uuid4().hex[:16]
    with execution_engine.begin() as connection:
        connection.execute(text("SET LOCAL ROLE schemapilot_execution_executor"))
        with pytest.raises(DBAPIError):
            _execute(
                connection,
                [{"kind": "add_column", "table": "phase10i_owned_probe", "column": column,
                  "data_type": "TEXT"}],
                binding,
            )
    with execution_engine.connect() as connection:
        assert connection.execute(
            text("SELECT count(*) FROM information_schema.columns WHERE table_schema='bookstore' "
                 "AND table_name='phase10i_owned_probe' AND column_name=:column"),
            {"column": column},
        ).scalar_one() == 0
        assert connection.execute(
            text("SELECT count(*) FROM schemapilot_execution.execution_ledger "
                 "WHERE migration_id=:migration"),
            {"migration": binding["migration_id"]},
        ).scalar_one() == 0


def test_concurrent_same_binding_applies_once(execution_engine: Engine) -> None:
    binding = _binding("concurrent")
    column = "x_" + uuid.uuid4().hex[:16]
    operations = [{"kind": "add_column", "table": "phase10i_owned_probe", "column": column,
                   "data_type": "TEXT"}]
    barrier = threading.Barrier(2)

    def attempt() -> str:
        with execution_engine.connect() as connection:
            transaction = connection.begin()
            connection.execute(text("SET LOCAL ROLE schemapilot_execution_executor"))
            binding_copy = dict(binding)
            binding_copy["baseline_schema_fingerprint"] = str(
                connection.execute(
                    text("SELECT schemapilot_execution.execution_schema_fingerprint()")
                ).scalar_one()
            )
            barrier.wait(timeout=10)
            try:
                _execute(connection, operations, binding_copy)
                transaction.commit()
                return "succeeded"
            except DBAPIError:
                transaction.rollback()
                return "rejected"

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _index: attempt(), range(2)))
    assert sorted(outcomes) == ["rejected", "succeeded"]
    with execution_engine.connect() as connection:
        assert connection.execute(
            text("SELECT count(*) FROM schemapilot_execution.execution_ledger "
                 "WHERE target_reference=:target AND migration_id=:migration"),
            {"target": binding["target_reference"], "migration": binding["migration_id"]},
        ).scalar_one() == 1
        assert connection.execute(
            text("SELECT count(*) FROM information_schema.columns WHERE table_schema='bookstore' "
                 "AND table_name='phase10i_owned_probe' AND column_name=:column"),
            {"column": column},
        ).scalar_one() == 1
