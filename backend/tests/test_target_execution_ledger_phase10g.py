"""Phase 10G target execution ledger tests.

PostgreSQL tests require a dedicated PostgreSQL 16 database named
``schemapilot_phase10g`` on loopback port 58866. They never use project
databases or the real target.
"""

from __future__ import annotations

import concurrent.futures
import importlib
import os
import re
import threading
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import DBAPIError, IntegrityError

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PROVISIONING_SQL = (
    BACKEND_ROOT.parent / "docker" / "target" / "10g_execution_ledger_v1.sql"
)
DATABASE_URL_ENV = "SCHEMAPILOT_PHASE10G_LEDGER_TEST_DATABASE_URL"
EXPECTED_DATABASE = "schemapilot_phase10g"
EXPECTED_PORT = 58866
LEDGER_SCHEMA = "schemapilot_execution"
LEDGER_TABLE = f"{LEDGER_SCHEMA}.execution_ledger"
_ledger_module: Any = None


def test_versioned_provisioning_script_is_separate_from_target_init() -> None:
    assert PROVISIONING_SQL.is_file(), "Phase 10G ledger provisioning script is missing."
    assert "CREATE SCHEMA" in PROVISIONING_SQL.read_text(encoding="utf-8")
    assert PROVISIONING_SQL.parent != BACKEND_ROOT.parent / "docker" / "target" / "init"


def test_repository_ledger_helper_is_separate_from_execution_route() -> None:
    module_path = BACKEND_ROOT / "app" / "services" / "target_execution_ledger.py"
    assert module_path.is_file(), "Caller-transaction ledger helper is missing."


def _database_url() -> str:
    value = os.environ.get(DATABASE_URL_ENV)
    if not value:
        pytest.skip(f"Set {DATABASE_URL_ENV} for the dedicated Phase 10G PostgreSQL tests.")
    parsed = make_url(value)
    assert parsed.drivername == "postgresql+psycopg"
    assert parsed.host == "127.0.0.1"
    assert parsed.port == EXPECTED_PORT
    assert parsed.database == EXPECTED_DATABASE
    return value


def _apply_provisioning(connection: Any) -> None:
    sql = PROVISIONING_SQL.read_text(encoding="utf-8")
    # A raw psycopg simple query accepts this complete multi-statement script.
    raw = connection.connection.driver_connection
    raw.execute(sql, prepare=False)
    raw.commit()


@pytest.fixture(scope="module")
def ledger_engine() -> Engine:
    global _ledger_module
    database_url = _database_url()
    engine = create_engine(database_url, pool_pre_ping=True, echo=False, hide_parameters=True)
    try:
        with engine.connect() as connection:
            database, version = connection.execute(
                text("SELECT current_database(), current_setting('server_version')")
            ).one()
            assert database == EXPECTED_DATABASE
            assert version.startswith("16."), "Phase 10G requires PostgreSQL 16."
            connection.commit()
            _apply_provisioning(connection)
            connection.commit()
            connection.exec_driver_sql("CREATE SCHEMA IF NOT EXISTS phase10g_atomic_test")
            connection.exec_driver_sql(
                "GRANT USAGE, CREATE ON SCHEMA phase10g_atomic_test "
                "TO schemapilot_execution_writer"
            )
            connection.commit()
        _ledger_module = importlib.import_module("app.services.target_execution_ledger")
        yield engine
    finally:
        engine.dispose()


def _record(tag: str, **overrides: Any) -> Any:
    record_type = getattr(_ledger_module, "ExecutionLedgerRecord")
    values: dict[str, Any] = {
        "target_reference": "target_" + uuid.uuid4().hex,
        "workflow_id": f"phase10g-workflow-{tag}",
        "migration_id": f"sp10g{uuid.uuid4().hex[:12]}",
        "artifact_checksum": "sha256:" + "a" * 64,
        "report_checksum": "sha256:" + "b" * 64,
        "evidence_fingerprint": "sha256:" + "c" * 64,
        "approval_decision_id": f"phase10g-decision-{tag}",
        "approver_identity": f"phase10g-approver-{tag}@example.test",
        "backup_id": f"phase10g-backup-{tag}",
        "backup_checksum": "sha256:" + "d" * 64,
        "baseline_schema_fingerprint": "sha256:" + "e" * 64,
        "resulting_schema_fingerprint": "sha256:" + "f" * 64,
        "execution_identity": f"phase10g-executor-{tag}",
        "postgres_version": "16.11",
        "outcome": "succeeded",
    }
    values.update(overrides)
    return record_type(**values)


def _insert(connection: Any, record: Any) -> Any:
    return _ledger_module.record_successful_execution(connection, record)


def _assume_writer(connection: Any) -> None:
    connection.execute(text("SET LOCAL ROLE schemapilot_execution_writer"))


def _unique_table() -> tuple[str, str]:
    name = "phase10g_ddl_" + uuid.uuid4().hex
    return name, f'CREATE TABLE phase10g_atomic_test."{name}" (id integer PRIMARY KEY)'


def test_ledger_schema_has_required_columns_and_version(ledger_engine: Engine) -> None:
    with ledger_engine.connect() as connection:
        version = connection.execute(
            text(f"SELECT version FROM {LEDGER_SCHEMA}.ledger_schema_version")
        ).scalar_one()
        columns = set(
            connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = :schema AND table_name = 'execution_ledger'"
                ),
                {"schema": LEDGER_SCHEMA},
            ).scalars()
        )
        constraints = set(
            connection.execute(
                text(
                    "SELECT conname FROM pg_constraint "
                    "WHERE conrelid = CAST(:table AS regclass) AND contype IN ('u', 'p')"
                ),
                {"table": LEDGER_TABLE},
            ).scalars()
        )
    assert version == 1
    assert columns == {
        "ledger_id", "target_reference", "workflow_id", "migration_id",
        "artifact_checksum", "report_checksum", "evidence_fingerprint",
        "approval_decision_id", "approver_identity", "backup_id",
        "backup_checksum", "baseline_schema_fingerprint",
        "resulting_schema_fingerprint", "execution_identity", "postgres_version",
        "executed_at", "outcome",
    }
    assert {
        "uq_execution_ledger_target_workflow_migration",
        "uq_execution_ledger_target_migration",
    } <= constraints


def test_provisioning_script_is_repeatable_and_versioned(ledger_engine: Engine) -> None:
    with ledger_engine.connect() as connection:
        _apply_provisioning(connection)
        connection.commit()
        version = connection.execute(
            text(f"SELECT version FROM {LEDGER_SCHEMA}.ledger_schema_version")
        ).scalar_one()
    assert version == 1


def test_provisioner_fails_closed_on_unknown_ledger_version(ledger_engine: Engine) -> None:
    with ledger_engine.begin() as connection:
        connection.execute(
            text(f"UPDATE {LEDGER_SCHEMA}.ledger_schema_version SET version = 999")
        )
    try:
        with pytest.raises(Exception, match="incompatible execution ledger schema version"):
            with ledger_engine.connect() as connection:
                _apply_provisioning(connection)
    finally:
        with ledger_engine.begin() as connection:
            connection.execute(
                text(f"UPDATE {LEDGER_SCHEMA}.ledger_schema_version SET version = 1")
            )


def test_unique_binding_and_conflicting_artifact_are_rejected(ledger_engine: Engine) -> None:
    record = _record(uuid.uuid4().hex)
    with ledger_engine.begin() as connection:
        _assume_writer(connection)
        _insert(connection, record)
    with pytest.raises(_ledger_module.LedgerDuplicateExecution):
        with ledger_engine.begin() as connection:
            _assume_writer(connection)
            _insert(connection, record)
    conflicting = _record(
        "conflict-" + uuid.uuid4().hex,
        target_reference=record.target_reference,
        workflow_id=record.workflow_id,
        migration_id=record.migration_id,
        artifact_checksum="sha256:" + "9" * 64,
    )
    with pytest.raises(_ledger_module.LedgerBindingConflict):
        with ledger_engine.begin() as connection:
            _assume_writer(connection)
            _insert(connection, conflicting)


def test_database_unique_constraint_rejects_duplicate_insert(ledger_engine: Engine) -> None:
    record = _record(uuid.uuid4().hex)
    with ledger_engine.begin() as connection:
        _assume_writer(connection)
        _insert(connection, record)
    parameters = {
        field: getattr(record, field)
        for field in (
            "target_reference", "workflow_id", "migration_id", "artifact_checksum",
            "report_checksum", "evidence_fingerprint", "approval_decision_id",
            "approver_identity", "backup_id", "backup_checksum",
            "baseline_schema_fingerprint", "resulting_schema_fingerprint",
            "execution_identity", "postgres_version", "outcome",
        )
    }
    with pytest.raises(IntegrityError):
        with ledger_engine.begin() as connection:
            _assume_writer(connection)
            connection.execute(
                text(
                    f"INSERT INTO {LEDGER_TABLE} ("
                    "target_reference, workflow_id, migration_id, artifact_checksum, "
                    "report_checksum, evidence_fingerprint, approval_decision_id, "
                    "approver_identity, backup_id, backup_checksum, baseline_schema_fingerprint, "
                    "resulting_schema_fingerprint, execution_identity, postgres_version, outcome) "
                    "VALUES (:target_reference, :workflow_id, :migration_id, :artifact_checksum, "
                    ":report_checksum, :evidence_fingerprint, :approval_decision_id, "
                    ":approver_identity, :backup_id, :backup_checksum, "
                    ":baseline_schema_fingerprint, :resulting_schema_fingerprint, "
                    ":execution_identity, :postgres_version, :outcome)"
                ),
                parameters,
            )


@pytest.mark.parametrize(
    "field",
    ["artifact_checksum", "report_checksum", "evidence_fingerprint", "approval_decision_id"],
)
def test_ledger_binding_fields_cannot_be_mutated_or_deleted(
    ledger_engine: Engine, field: str
) -> None:
    record = _record(uuid.uuid4().hex)
    with ledger_engine.begin() as connection:
        _insert(connection, record)
    # Use the table owner to prove the protection trigger, not merely ACL denial.
    with ledger_engine.begin() as connection:
        connection.execute(text("SET LOCAL ROLE schemapilot_execution_owner"))
        with pytest.raises(DBAPIError, match="append-only"):
            connection.execute(
                text(f"UPDATE {LEDGER_TABLE} SET {field} = :value WHERE workflow_id = :id"),
                {
                    "value": (
                        "changed-decision"
                        if field == "approval_decision_id"
                        else "sha256:" + "0" * 64
                    ),
                    "id": record.workflow_id,
                },
            )
    with ledger_engine.begin() as connection:
        connection.execute(text("SET LOCAL ROLE schemapilot_execution_owner"))
        with pytest.raises(DBAPIError, match="append-only"):
            connection.execute(
                text(f"DELETE FROM {LEDGER_TABLE} WHERE workflow_id = :id"),
                {"id": record.workflow_id},
            )
    with ledger_engine.begin() as connection:
        connection.execute(text("SET LOCAL ROLE schemapilot_execution_owner"))
        with pytest.raises(DBAPIError, match="append-only"):
            connection.execute(text(f"TRUNCATE {LEDGER_TABLE}"))


def test_append_only_permissions_and_public_access(ledger_engine: Engine) -> None:
    with ledger_engine.connect() as connection:
        permissions = connection.execute(
            text(
                "SELECT has_schema_privilege('schemapilot_execution_writer', :schema, 'USAGE') "
                "AS writer_usage, has_table_privilege('schemapilot_execution_writer', "
                ":table, 'INSERT') AS writer_insert, "
                "has_schema_privilege('schemapilot_execution_writer', :schema, 'CREATE') "
                "AS writer_create, "
                "has_table_privilege('schemapilot_execution_writer', :table, 'UPDATE') "
                "AS writer_update, has_table_privilege('schemapilot_execution_writer', "
                ":table, 'DELETE') AS writer_delete"
            ),
            {"schema": LEDGER_SCHEMA, "table": LEDGER_TABLE},
        ).one()
        acl = connection.execute(
            text(
                "SELECT COALESCE(bool_or(grantee = 0), false) FROM "
                "aclexplode((SELECT nspacl FROM pg_namespace WHERE nspname = :schema))"
            ),
            {"schema": LEDGER_SCHEMA},
        ).scalar_one()
        public_table_write = connection.execute(
            text(
                "SELECT COALESCE(bool_or(grantee = 0 AND privilege_type IN "
                "('INSERT', 'UPDATE', 'DELETE', 'TRUNCATE')), false) FROM "
                "aclexplode((SELECT relacl FROM pg_class "
                "WHERE oid = CAST(:table AS regclass)))"
            ),
            {"table": LEDGER_TABLE},
        ).scalar_one()
        unrelated_role = "phase10g_unrelated_" + uuid.uuid4().hex[:16]
        connection.exec_driver_sql(f"CREATE ROLE {unrelated_role} NOLOGIN")
        unrelated = connection.execute(
            text(
                "SELECT has_schema_privilege(:role, :schema, 'USAGE'), "
                "has_table_privilege(:role, :table, 'INSERT'), "
                "has_table_privilege(:role, :table, 'UPDATE'), "
                "has_table_privilege(:role, :table, 'DELETE')"
            ),
            {"role": unrelated_role, "schema": LEDGER_SCHEMA, "table": LEDGER_TABLE},
        ).one()
        owner = connection.execute(
            text(
                "SELECT pg_get_userbyid(relowner) FROM pg_class "
                "WHERE oid = CAST(:table AS regclass)"
            ),
            {"table": LEDGER_TABLE},
        ).scalar_one()
        role_attributes = connection.execute(
            text(
                "SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, "
                "rolreplication, rolbypassrls FROM pg_roles "
                "WHERE rolname IN ('schemapilot_execution_owner', 'schemapilot_execution_writer') "
                "ORDER BY rolname"
            )
        ).all()
    assert permissions == (True, True, False, False, False)
    assert acl is False
    assert public_table_write is False
    assert unrelated == (False, False, False, False)
    assert owner == "schemapilot_execution_owner"
    assert role_attributes == [(False, False, False, False, False, False)] * 2


def test_atomic_ddl_and_ledger_rollback_and_commit(ledger_engine: Engine) -> None:
    rollback_name, rollback_ddl = _unique_table()
    rollback_record = _record(uuid.uuid4().hex)
    with pytest.raises(RuntimeError, match="force transaction rollback"):
        with ledger_engine.begin() as connection:
            _assume_writer(connection)
            connection.exec_driver_sql(rollback_ddl)
            _insert(connection, rollback_record)
            raise RuntimeError("force transaction rollback")
    commit_name, commit_ddl = _unique_table()
    commit_record = _record(uuid.uuid4().hex)
    with ledger_engine.begin() as connection:
        _assume_writer(connection)
        connection.exec_driver_sql(commit_ddl)
        _insert(connection, commit_record)
    with ledger_engine.connect() as connection:
        rollback_table = connection.execute(
            text("SELECT to_regclass(:name)"),
            {"name": f"phase10g_atomic_test.{rollback_name}"},
        ).scalar_one()
        committed_table = connection.execute(
            text("SELECT to_regclass(:name)"),
            {"name": f"phase10g_atomic_test.{commit_name}"},
        ).scalar_one()
        committed_record = connection.execute(
            text(f"SELECT count(*) FROM {LEDGER_TABLE} WHERE workflow_id = :id"),
            {"id": commit_record.workflow_id},
        ).scalar_one()
        rolled_back_record = connection.execute(
            text(f"SELECT count(*) FROM {LEDGER_TABLE} WHERE workflow_id = :id"),
            {"id": rollback_record.workflow_id},
        ).scalar_one()
    assert rollback_table is None and rolled_back_record == 0
    assert committed_table == f"phase10g_atomic_test.{commit_name}" and committed_record == 1


def test_concurrent_duplicate_binding_records_only_one_success(ledger_engine: Engine) -> None:
    record = _record(uuid.uuid4().hex)
    barrier = threading.Barrier(2)

    def attempt() -> str:
        try:
            with ledger_engine.begin() as connection:
                _assume_writer(connection)
                barrier.wait(timeout=10)
                _insert(connection, record)
            return "inserted"
        except _ledger_module.LedgerDuplicateExecution:
            return "duplicate"

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: attempt(), range(2)))
    assert sorted(outcomes) == ["duplicate", "inserted"]


def test_record_contains_no_private_uuid_url_or_credential_fields(ledger_engine: Engine) -> None:
    record = _record(uuid.uuid4().hex)
    representation = repr(record).casefold()
    assert "password" not in representation
    assert "database_url" not in representation
    assert "installation_uuid" not in representation
    uuid_pattern = r"[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
    assert not re.search(uuid_pattern, representation)
    with ledger_engine.begin() as connection:
        _assume_writer(connection)
        _insert(connection, record)
    with ledger_engine.connect() as connection:
        stored_columns = set(
            connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = :schema AND table_name = 'execution_ledger'"
                ),
                {"schema": LEDGER_SCHEMA},
            ).scalars()
        )
    assert not {"installation_uuid", "database_url", "credential", "password"} & stored_columns


def test_missing_execution_binding_is_reported_without_retry(ledger_engine: Engine) -> None:
    lookup = _ledger_module.find_execution_record
    with ledger_engine.connect() as connection:
        result = lookup(
            connection,
            target_reference="target_" + uuid.uuid4().hex,
            migration_id="sp10g" + uuid.uuid4().hex[:12],
        )
    assert result is None

