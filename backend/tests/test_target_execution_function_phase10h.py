"""Phase 10H restricted execution-function contract.

PostgreSQL tests require a dedicated PostgreSQL 16 database named
``schemapilot_phase10h`` on loopback port 58867. They never target project DBs.
"""

from __future__ import annotations

import json
import os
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
DATABASE_URL_ENV = "SCHEMAPILOT_PHASE10H_TEST_DATABASE_URL"
EXPECTED_DATABASE = "schemapilot_phase10h"
EXPECTED_PORT = 58867
FUNCTION = "schemapilot_execution.execute_migration_operations"


def test_versioned_execution_script_is_separate_from_target_initialization() -> None:
    assert EXECUTION_SQL.is_file(), "Phase 10H versioned execution script is missing."
    assert EXECUTION_SQL.parent == REPO_ROOT / "docker" / "target"
    assert EXECUTION_SQL.parent != REPO_ROOT / "docker" / "target" / "init"


def test_execution_script_declares_restricted_security_definer_contract() -> None:
    assert EXECUTION_SQL.is_file(), "Phase 10H execution script is missing."
    sql = EXECUTION_SQL.read_text(encoding="utf-8").casefold()
    assert "security definer" in sql
    assert "set search_path" in sql
    assert "revoke all" in sql and "from public" in sql
    assert "schemapilot_execution_owner" in sql
    assert "schemapilot_execution_executor" in sql


def _database_url() -> str:
    value = os.environ.get(DATABASE_URL_ENV)
    if not value:
        pytest.skip(f"Set {DATABASE_URL_ENV} for dedicated Phase 10H PostgreSQL tests.")
    parsed = make_url(value)
    assert parsed.drivername == "postgresql+psycopg"
    assert parsed.host == "127.0.0.1"
    assert parsed.port == EXPECTED_PORT
    assert parsed.database == EXPECTED_DATABASE
    assert parsed.password is None, "Keep test credentials out of the database URL."
    return value


def _apply_sql(connection: Any, path: Path) -> None:
    raw = connection.connection.driver_connection
    raw.execute(path.read_text(encoding="utf-8"), prepare=False)
    raw.commit()


@pytest.fixture(scope="module")
def execution_engine() -> Engine:
    engine = create_engine(
        _database_url(), pool_pre_ping=True, echo=False, hide_parameters=True
    )
    try:
        with engine.connect() as connection:
            database, version = connection.execute(
                text("SELECT current_database(), current_setting('server_version')")
            ).one()
            assert database == EXPECTED_DATABASE
            assert version.startswith("16."), "Phase 10H requires PostgreSQL 16."
            connection.commit()
            _apply_sql(connection, LEDGER_SQL)
            if EXECUTION_SQL.is_file():
                _apply_sql(connection, EXECUTION_SQL)
            connection.execute(
                text(
                    "DO $role$ BEGIN "
                    "IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles "
                    "WHERE rolname = 'phase10h_runtime_test') THEN "
                    "CREATE ROLE phase10h_runtime_test NOLOGIN NOSUPERUSER "
                    "NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS; "
                    "END IF; END $role$"
                )
            )
            connection.execute(
                text(
                    "GRANT schemapilot_execution_executor TO phase10h_runtime_test"
                )
            )
            connection.commit()
        yield engine
    finally:
        engine.dispose()


def _table_name() -> str:
    return "phase10h_" + uuid.uuid4().hex[:20]


def _create_owned_table(connection: Any, table: str) -> None:
    connection.execute(text("CREATE SCHEMA IF NOT EXISTS bookstore"))
    connection.execute(text("ALTER SCHEMA bookstore OWNER TO schemapilot_execution_owner"))
    connection.execute(text("SET LOCAL ROLE schemapilot_execution_owner"))
    connection.execute(text(f'CREATE TABLE "bookstore"."{table}" ("id" INTEGER PRIMARY KEY)'))
    connection.execute(text("RESET ROLE"))


def _call(connection: Any, operations: object) -> Any:
    return connection.execute(
        text(f"SELECT {FUNCTION}(CAST(:operations AS jsonb))"),
        {"operations": json.dumps(operations)},
    ).scalar_one()


def _assert_function_rejects(connection: Any, operations: object) -> None:
    with pytest.raises(DBAPIError) as caught, connection.begin_nested():
        _call(connection, operations)
    # Undefined-function is infrastructure absence, not policy enforcement.
    assert getattr(caught.value.orig, "sqlstate", None) != "42883"


def _operation(kind: str, table: str, **fields: object) -> dict[str, object]:
    return {"kind": kind, "table": table, **fields}


def test_function_owner_search_path_and_public_execute_are_restricted(
    execution_engine: Engine,
) -> None:
    with execution_engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT pg_get_userbyid(p.proowner), p.prosecdef, "
                "p.proconfig, EXISTS ("
                "SELECT 1 FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a "
                "WHERE a.grantee = 0 AND a.privilege_type = 'EXECUTE') "
                "FROM pg_proc p WHERE p.oid = CAST(:function AS regprocedure)"
            ),
            {"function": f"{FUNCTION}(jsonb)"},
        ).one()
    assert row[0] == "schemapilot_execution_owner"
    assert row[1] is True
    assert any("search_path=pg_catalog, pg_temp" in setting for setting in row[2] or [])
    assert row[3] is False
    with execution_engine.connect() as connection:
        role_flags = connection.execute(
            text(
                "SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, "
                "rolreplication, rolbypassrls FROM pg_catalog.pg_roles "
                "WHERE rolname IN ('schemapilot_execution_owner', "
                "'schemapilot_execution_executor', 'schemapilot_execution_writer') "
                "ORDER BY rolname"
            )
        ).all()
    assert role_flags == [(False, False, False, False, False, False)] * 3


def test_function_version_record_matches_installed_function(execution_engine: Engine) -> None:
    with execution_engine.connect() as connection:
        version, stored_fingerprint, actual_fingerprint = connection.execute(
            text(
                "SELECT v.version, v.function_body_md5, md5(p.prosrc) "
                "FROM schemapilot_execution.execution_function_version v "
                "JOIN pg_catalog.pg_proc p ON p.oid = "
                "'schemapilot_execution.execute_migration_operations(jsonb)'::regprocedure "
                "WHERE v.singleton"
            )
        ).one()
    assert version == 1
    assert stored_fingerprint == actual_fingerprint


def test_executor_can_call_function_but_cannot_directly_mutate_or_assume_roles(
    execution_engine: Engine,
) -> None:
    with execution_engine.begin() as connection:
        table = _table_name()
        _create_owned_table(connection, table)
        role_exists = connection.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_roles "
                "WHERE rolname = 'schemapilot_execution_executor')"
            )
        ).scalar_one()
        assert role_exists, "Execution executor role is missing."
        connection.execute(text("SET LOCAL ROLE schemapilot_execution_executor"))
        assert connection.execute(
            text("SELECT has_function_privilege(current_user, :f, 'EXECUTE')"),
            {"f": f"{FUNCTION}(jsonb)"},
        ).scalar_one()
        direct_write_statements = (
            "CREATE TABLE bookstore.phase10h_direct_ddl(id integer)",
            f'ALTER TABLE "bookstore"."{table}" ADD COLUMN "direct_ddl" TEXT',
            "INSERT INTO schemapilot_execution.execution_ledger ("
            "target_reference, workflow_id, migration_id, artifact_checksum, report_checksum, "
            "evidence_fingerprint, approval_decision_id, approver_identity, backup_id, "
            "backup_checksum, baseline_schema_fingerprint, resulting_schema_fingerprint, "
            "execution_identity, postgres_version, outcome) VALUES ("
            "'target_0123456789abcdef', 'w', 'm', 'sha256:" + "a" * 64 + "', 'sha256:"
            + "b" * 64 + "', 'sha256:" + "c" * 64 + "', 'd', 'e', 'f', 'sha256:"
            + "d" * 64 + "', 'sha256:" + "e" * 64 + "', 'sha256:" + "f" * 64
            + "', 'g', '16', 'succeeded')",
            "UPDATE schemapilot_execution.execution_ledger SET outcome = 'succeeded'",
            "DELETE FROM schemapilot_execution.execution_ledger",
            "TRUNCATE schemapilot_execution.execution_ledger",
        )
        for statement in direct_write_statements:
            with pytest.raises(DBAPIError):
                with connection.begin_nested():
                    connection.execute(text(statement))
        for role in ("schemapilot_execution_owner", "schemapilot_execution_writer"):
            assert connection.execute(
                text("SELECT pg_catalog.pg_has_role(current_user, :role, 'MEMBER')"),
                {"role": role},
            ).scalar_one() is False
        assert _call(
            connection,
            [_operation("add_column", table, column="allowed_by_function", data_type="TEXT")],
        ) == 1
        assert connection.execute(
            text("SELECT has_schema_privilege(current_user, 'schemapilot_execution', 'USAGE')")
        ).scalar_one()
        assert not connection.execute(
            text("SELECT has_schema_privilege(current_user, 'schemapilot_execution', 'CREATE')")
        ).scalar_one()
        assert not connection.execute(
            text(
                "SELECT has_table_privilege(current_user, "
                "'schemapilot_execution.execution_ledger', "
                "'SELECT,INSERT,UPDATE,DELETE,TRUNCATE')"
            )
        ).scalar_one()


def test_non_superuser_executor_cannot_set_role_owner_or_writer(
    execution_engine: Engine,
) -> None:
    table = _table_name()
    with execution_engine.begin() as connection:
        _create_owned_table(connection, table)

    connection = execution_engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        connection.exec_driver_sql("SET SESSION AUTHORIZATION phase10h_runtime_test")
        connection.exec_driver_sql("SET ROLE schemapilot_execution_executor")
        result = _call(
            connection,
            [_operation("add_column", table, column="runtime_allowed", data_type="TEXT")],
        )
        assert result == 1
        for role in ("schemapilot_execution_owner", "schemapilot_execution_writer"):
            with pytest.raises(DBAPIError):
                connection.exec_driver_sql(f"SET ROLE {role}")
    finally:
        connection.invalidate()
        connection.close()


def test_function_refuses_objects_not_owned_by_protected_executor(execution_engine: Engine) -> None:
    table = _table_name()
    with execution_engine.begin() as connection:
        connection.execute(
            text(f'CREATE TABLE "bookstore"."{table}" ("id" INTEGER PRIMARY KEY)')
        )
        with pytest.raises(DBAPIError) as caught:
            with connection.begin_nested():
                _call(
                    connection,
                    [_operation("add_column", table, column="not_allowed", data_type="TEXT")],
                )
        assert getattr(caught.value.orig, "sqlstate", None) == "42501"


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        [],
        "ALTER TABLE bookstore.users DROP COLUMN email;",
        [{"kind": "execute_sql", "sql": "SELECT 1"}],
        [
            {
                "kind": "add_column", "table": "x", "column": "c",
                "data_type": "TEXT", "sql": "DROP TABLE x",
            }
        ],
        [
            {
                "kind": "add_column", "schema": "public", "table": "x",
                "column": "c", "data_type": "TEXT",
            }
        ],
        [
            {
                "kind": "add_column", "table": "x; DROP TABLE users",
                "column": "c", "data_type": "TEXT",
            }
        ],
        [
            {
                "kind": "add_column", "table": "x", "column": "c",
                "data_type": "TEXT; DROP TABLE x",
            }
        ],
        [
            {
                "kind": "add_column", "table": "x", "column": "c",
                "data_type": "TEXT", "nullable": False,
            }
        ],
        [
            {
                "kind": "add_column", "table": "x", "column": "c",
                "data_type": "TEXT", "default": "1",
            }
        ],
        [{"kind": "destructive", "table": "x", "column": "c"}],
        [{"kind": "add_constraint", "table": "x"}],
        [
            {
                "kind": "add_index", "table": "x", "index_name": "i",
                "columns": ["id"], "concurrently": True,
            }
        ],
        [{"kind": "add_index", "table": "x", "index_name": "i;drop", "columns": ["id"]}],
        [{"kind": "add_index", "table": "x", "index_name": "i", "columns": ["id;drop"]}],
        [{"kind": "rename_table", "table": "x", "new_name": "y", "sql": "COMMIT"}],
        [{"kind": "grant", "table": "x", "role": "postgres"}],
        [{"kind": "commit", "table": "x"}],
        [{"kind": "add_column", "table": "x", "column": 42, "data_type": "TEXT"}],
        [{"kind": "add_index", "table": "x", "index_name": "ix", "columns": ["id", 5]}],
        [{"kind": "add_column", "table": 17, "column": "c", "data_type": "TEXT"}],
    ],
)
def test_arbitrary_or_unsupported_operation_payloads_are_rejected(
    execution_engine: Engine, payload: object
) -> None:
    with execution_engine.begin() as connection:
        _assert_function_rejects(connection, payload)


@pytest.mark.parametrize(
    "kind,fields",
    [
        ("add_column", {"column": "added", "data_type": "TEXT"}),
        ("add_index", {"index_name": "phase10h_idx", "columns": ["id"]}),
        ("rename_column", {"old_name": "id", "new_name": "renamed_id"}),
        ("rename_table", {"new_name": "renamed_table"}),
    ],
)
def test_supported_typed_operations_apply_inside_caller_transaction(
    execution_engine: Engine, kind: str, fields: dict[str, object]
) -> None:
    table = _table_name()
    operation_fields = dict(fields)
    if kind == "add_index":
        operation_fields["index_name"] = f"i_{table[9:]}"
    if kind == "rename_table":
        operation_fields["new_name"] = f"r_{table[9:]}"
    with execution_engine.begin() as connection:
        _create_owned_table(connection, table)
        assert _call(connection, [_operation(kind, table, **operation_fields)]) == 1
        if kind == "add_column":
            assert connection.execute(
                text(
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE table_schema='bookstore' AND table_name=:table AND column_name='added'"
                ),
                {"table": table},
            ).scalar_one() == 1
        elif kind == "add_index":
            assert connection.execute(
                text(
                    "SELECT count(*) FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
                    "WHERE n.nspname='bookstore' AND c.relname=:index AND c.relkind='i'"
                ),
                {"index": operation_fields["index_name"]},
            ).scalar_one() == 1
        elif kind == "rename_column":
            assert connection.execute(
                text(
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE table_schema='bookstore' AND table_name=:table "
                    "AND column_name=:column"
                ),
                {"table": table, "column": operation_fields["new_name"]},
            ).scalar_one() == 1
        else:
            assert connection.execute(
                text(
                    "SELECT count(*) FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
                    "WHERE n.nspname='bookstore' AND c.relname=:table AND c.relkind='r'"
                ),
                {"table": operation_fields["new_name"]},
            ).scalar_one() == 1


def test_caller_rollback_reverts_execution_function_ddl(execution_engine: Engine) -> None:
    table = _table_name()
    with execution_engine.connect() as connection:
        transaction = connection.begin()
        _create_owned_table(connection, table)
        _call(connection, [_operation("add_column", table, column="rolled_back", data_type="TEXT")])
        transaction.rollback()
    with execution_engine.connect() as connection:
        exists = connection.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
                "WHERE table_schema='bookstore' AND table_name=:table "
                "AND column_name='rolled_back')"
            ),
            {"table": table},
        ).scalar_one()
    assert exists is False


def test_caller_commit_persists_execution_function_ddl(execution_engine: Engine) -> None:
    table = _table_name()
    with execution_engine.begin() as connection:
        _create_owned_table(connection, table)
        _call(connection, [_operation("add_column", table, column="committed", data_type="TEXT")])
    with execution_engine.connect() as connection:
        exists = connection.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
                "WHERE table_schema='bookstore' AND table_name=:table "
                "AND column_name='committed')"
            ),
            {"table": table},
        ).scalar_one()
    assert exists is True


def test_function_failure_rolls_back_earlier_operation_in_same_batch(
    execution_engine: Engine,
) -> None:
    table = _table_name()
    with execution_engine.begin() as connection:
        _create_owned_table(connection, table)
        _assert_function_rejects(
            connection,
            [
                _operation("add_column", table, column="first", data_type="TEXT"),
                {"kind": "drop_table", "table": table},
            ],
        )
    with execution_engine.connect() as connection:
        exists = connection.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
                "WHERE table_schema='bookstore' AND table_name=:table AND column_name='first')"
            ),
            {"table": table},
        ).scalar_one()
    assert exists is False

