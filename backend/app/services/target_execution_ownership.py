"""Read-only bookstore ownership readiness for Phase 10 restricted execution.

Phase 10H's SECURITY DEFINER function requires eligible ``bookstore`` tables to
be owned by ``schemapilot_execution_owner``. The opt-in transfer script
``docker/target/10k_bookstore_execution_ownership_v1.sql`` may be applied only
to disposable databases whose name starts with ``schemapilot_phase10i``.

This module never applies ownership changes. The readiness query and assertion
are safe to run against any database (including the persistent target).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import text

EXECUTION_OWNER_ROLE = "schemapilot_execution_owner"
BOOKSTORE_SCHEMA = "bookstore"
OWNERSHIP_SCRIPT_FILENAME = "10k_bookstore_execution_ownership_v1.sql"
DISPOSABLE_DATABASE_PREFIX = "schemapilot_phase10i"
PERSISTENT_TARGET_DATABASE = "schemapilot_target"

# Relation kinds Phase 10H / 10K treat as required bookstore ownership surface.
REQUIRED_RELATION_KINDS: tuple[str, ...] = ("r", "p", "S")

# Fixed relation-kind filter matches REQUIRED_RELATION_KINDS (r/p/S). Kept as
# literals so the readiness query needs no array bind parameters.
BOOKSTORE_OWNERSHIP_READINESS_SQL = """
SELECT
    current_database() AS database_name,
    EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
         WHERE rolname = :owner_role
    ) AS owner_role_exists,
    EXISTS (
        SELECT 1 FROM pg_catalog.pg_namespace
         WHERE nspname = :schema_name
    ) AS schema_exists,
    (
        SELECT pg_catalog.pg_get_userbyid(n.nspowner)
          FROM pg_catalog.pg_namespace n
         WHERE n.nspname = :schema_name
    ) AS schema_owner,
    COALESCE((
        SELECT count(*)::integer
          FROM pg_catalog.pg_class c
          JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = :schema_name
           AND c.relkind IN ('r', 'p', 'S')
    ), 0) AS relation_count,
    COALESCE((
        SELECT count(*)::integer
          FROM pg_catalog.pg_class c
          JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = :schema_name
           AND c.relkind IN ('r', 'p', 'S')
           AND pg_catalog.pg_get_userbyid(c.relowner) IS DISTINCT FROM :owner_role
    ), 0) AS unexpected_owner_count
"""


@dataclass(frozen=True)
class BookstoreOwnershipRequirement:
    """Pure description of the ownership surface Phase 10H expects."""

    schema_name: str
    owner_role: str
    relation_kinds: tuple[str, ...]
    disposable_database_prefix: str
    ownership_script_filename: str
    persistent_target_database: str


def required_bookstore_ownership() -> BookstoreOwnershipRequirement:
    """Return the least-surprise ownership contract for restricted execution."""

    return BookstoreOwnershipRequirement(
        schema_name=BOOKSTORE_SCHEMA,
        owner_role=EXECUTION_OWNER_ROLE,
        relation_kinds=REQUIRED_RELATION_KINDS,
        disposable_database_prefix=DISPOSABLE_DATABASE_PREFIX,
        ownership_script_filename=OWNERSHIP_SCRIPT_FILENAME,
        persistent_target_database=PERSISTENT_TARGET_DATABASE,
    )


def ownership_script_path(repo_root: Path | None = None) -> Path:
    """Resolve the versioned opt-in SQL script (not under docker/target/init/)."""

    root = repo_root if repo_root is not None else Path(__file__).resolve().parents[3]
    return root / "docker" / "target" / OWNERSHIP_SCRIPT_FILENAME


def is_disposable_ownership_database(database_name: str) -> bool:
    """True when a database name matches the opt-in disposable Phase 10I prefix."""

    return isinstance(database_name, str) and database_name.startswith(
        DISPOSABLE_DATABASE_PREFIX
    )


@dataclass(frozen=True)
class BookstoreOwnershipReadiness:
    """Structured ownership readiness for preflight (never mutates the database)."""

    status: str  # ready | not_ready | not_checked
    detail: str | None = None
    database_name: str | None = None
    owner_role_exists: bool | None = None
    schema_exists: bool | None = None
    schema_owner: str | None = None
    relation_count: int | None = None
    unexpected_owner_count: int | None = None


def evaluate_bookstore_ownership_readiness(
    row: dict[str, Any] | None,
) -> BookstoreOwnershipReadiness:
    """Pure evaluation of a readiness query row into a structured status.

    Pass ``None`` when no connection/row is available (for example the HTTP
    evidence-only preflight, which must not open the target database).
    """

    if row is None:
        return BookstoreOwnershipReadiness(
            status="not_checked",
            detail=(
                "bookstore ownership readiness was not inspected; "
                "HTTP evidence preflight does not open a target connection"
            ),
        )

    requirement = required_bookstore_ownership()
    database_name = row.get("database_name")
    owner_role_exists = bool(row.get("owner_role_exists"))
    schema_exists = bool(row.get("schema_exists"))
    schema_owner = row.get("schema_owner")
    relation_count = int(row.get("relation_count") or 0)
    unexpected_owner_count = int(row.get("unexpected_owner_count") or 0)

    if not owner_role_exists:
        return BookstoreOwnershipReadiness(
            status="not_ready",
            detail=f"role {requirement.owner_role!r} is missing",
            database_name=database_name,
            owner_role_exists=False,
            schema_exists=schema_exists,
            schema_owner=schema_owner,
            relation_count=relation_count,
            unexpected_owner_count=unexpected_owner_count,
        )
    if not schema_exists:
        return BookstoreOwnershipReadiness(
            status="not_ready",
            detail=f"schema {requirement.schema_name!r} is missing",
            database_name=database_name,
            owner_role_exists=True,
            schema_exists=False,
            schema_owner=schema_owner,
            relation_count=relation_count,
            unexpected_owner_count=unexpected_owner_count,
        )
    if schema_owner != requirement.owner_role:
        return BookstoreOwnershipReadiness(
            status="not_ready",
            detail=(
                f"schema {requirement.schema_name!r} is owned by {schema_owner!r}, "
                f"expected {requirement.owner_role!r}"
            ),
            database_name=database_name,
            owner_role_exists=True,
            schema_exists=True,
            schema_owner=schema_owner,
            relation_count=relation_count,
            unexpected_owner_count=unexpected_owner_count,
        )
    if unexpected_owner_count != 0:
        return BookstoreOwnershipReadiness(
            status="not_ready",
            detail=(
                f"{unexpected_owner_count} bookstore relation(s) are not owned by "
                f"{requirement.owner_role!r}"
            ),
            database_name=database_name,
            owner_role_exists=True,
            schema_exists=True,
            schema_owner=schema_owner,
            relation_count=relation_count,
            unexpected_owner_count=unexpected_owner_count,
        )
    return BookstoreOwnershipReadiness(
        status="ready",
        detail=None,
        database_name=database_name,
        owner_role_exists=True,
        schema_exists=True,
        schema_owner=schema_owner,
        relation_count=relation_count,
        unexpected_owner_count=0,
    )


def inspect_bookstore_ownership_readiness(connection: Any) -> BookstoreOwnershipReadiness:
    """Run the SELECT-only readiness query and return a structured status.

    Safe against any database: never issues ALTER OWNER / GRANT. Callers that
    must not open a target connection should use
    ``evaluate_bookstore_ownership_readiness(None)`` instead.
    """

    requirement = required_bookstore_ownership()
    row = (
        connection.execute(
            text(BOOKSTORE_OWNERSHIP_READINESS_SQL),
            {
                "owner_role": requirement.owner_role,
                "schema_name": requirement.schema_name,
            },
        )
        .mappings()
        .one()
    )
    return evaluate_bookstore_ownership_readiness(dict(row))


def assert_bookstore_owned_by_execution_owner(connection: Any) -> None:
    """Read-only check that bookstore schema/relations match the execution owner.

    Safe against any database: this function only SELECTs catalog metadata and
    never issues ALTER OWNER / GRANT statements.
    """

    readiness = inspect_bookstore_ownership_readiness(connection)
    if readiness.status == "ready":
        return
    detail = readiness.detail or "bookstore ownership is not ready"
    raise RuntimeError(f"execution ownership readiness failed: {detail}")
