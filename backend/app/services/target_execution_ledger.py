"""Append-only Phase 10G execution ledger persistence.

This module records a successful result using a caller-owned PostgreSQL
transaction. It does not execute migration SQL, open a connection, or commit.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

_CHECKSUM = re.compile(r"^sha256:[0-9a-f]{64}$")
_TARGET_REFERENCE = re.compile(r"^target_[a-z0-9_-]{16,120}$")


class LedgerRecordError(Exception):
    """Safe ledger error without values from the attempted record."""


class LedgerDuplicateExecution(LedgerRecordError):
    """The target and migration already have a successful ledger entry."""


class LedgerBindingConflict(LedgerRecordError):
    """An existing successful execution has a different immutable binding."""


@dataclass(frozen=True)
class ExecutionLedgerRecord:
    target_reference: str
    workflow_id: str
    migration_id: str
    artifact_checksum: str
    report_checksum: str
    evidence_fingerprint: str
    approval_decision_id: str
    approver_identity: str
    backup_id: str
    backup_checksum: str
    baseline_schema_fingerprint: str
    resulting_schema_fingerprint: str
    execution_identity: str
    postgres_version: str
    outcome: str

# Backward compatibility alias
ExecutionLedgerEntry = ExecutionLedgerRecord


def record_successful_execution(
    connection: Connection,
    record: ExecutionLedgerRecord,
) -> int:
    """Append one successful record inside ``connection``'s transaction.

    The caller must have already opened the transaction that applies the
    corresponding DDL. This helper never commits that transaction.
    """

    _validate(record)
    lock_key = (
        f"{len(record.target_reference)}:{record.target_reference}"
        f"{record.migration_id}"
    )
    connection.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
        {"lock_key": lock_key},
    )
    existing = connection.execute(
        text(
            "SELECT workflow_id, migration_id, artifact_checksum, report_checksum, "
            "evidence_fingerprint, approval_decision_id, approver_identity, backup_id, "
            "backup_checksum, baseline_schema_fingerprint, resulting_schema_fingerprint, "
            "execution_identity, postgres_version, outcome "
            "FROM schemapilot_execution.execution_ledger "
            "WHERE target_reference = :target_reference AND migration_id = :migration_id "
        ),
        {"target_reference": record.target_reference, "migration_id": record.migration_id},
    ).mappings().first()
    if existing is not None:
        _raise_existing_binding(record, existing)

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
    insert_sql = text(
        "INSERT INTO schemapilot_execution.execution_ledger ("
        "target_reference, workflow_id, migration_id, artifact_checksum, report_checksum, "
        "evidence_fingerprint, approval_decision_id, approver_identity, backup_id, "
        "backup_checksum, baseline_schema_fingerprint, resulting_schema_fingerprint, "
        "execution_identity, postgres_version, outcome) VALUES ("
        ":target_reference, :workflow_id, :migration_id, :artifact_checksum, :report_checksum, "
        ":evidence_fingerprint, :approval_decision_id, :approver_identity, :backup_id, "
        ":backup_checksum, :baseline_schema_fingerprint, :resulting_schema_fingerprint, "
        ":execution_identity, :postgres_version, :outcome) RETURNING ledger_id"
    )
    try:
        with connection.begin_nested():
            ledger_id = connection.execute(insert_sql, parameters).scalar_one()
    except IntegrityError as exc:
        constraint_name = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
        if constraint_name in {
            "uq_execution_ledger_target_migration",
            "uq_execution_ledger_target_workflow_migration",
        }:
            existing = connection.execute(
                text(
                    "SELECT workflow_id, migration_id, artifact_checksum, report_checksum, "
                    "evidence_fingerprint, approval_decision_id, approver_identity, backup_id, "
                    "backup_checksum, baseline_schema_fingerprint, resulting_schema_fingerprint, "
                    "execution_identity, postgres_version, outcome "
                    "FROM schemapilot_execution.execution_ledger "
                    "WHERE target_reference = :target_reference AND migration_id = :migration_id "
                ),
                {"target_reference": record.target_reference, "migration_id": record.migration_id},
            ).mappings().first()
            if existing is not None:
                _raise_existing_binding(record, existing)
        raise
    return int(ledger_id)


def find_execution_record(
    connection: Connection,
    *,
    target_reference: str,
    migration_id: str,
) -> object | None:
    """Read a successful binding for uncertain-commit reconciliation.

    A missing binding returns ``None``; this function never retries execution.
    """

    if not _TARGET_REFERENCE.fullmatch(target_reference) or not migration_id:
        raise LedgerRecordError("Execution ledger lookup binding is invalid.")
    return (
        connection.execute(
            text(
                "SELECT ledger_id, target_reference, workflow_id, migration_id, "
                "artifact_checksum, report_checksum, evidence_fingerprint, "
                "approval_decision_id, approver_identity, backup_id, backup_checksum, "
                "baseline_schema_fingerprint, resulting_schema_fingerprint, "
                "execution_identity, postgres_version, executed_at, outcome "
                "FROM schemapilot_execution.execution_ledger "
                "WHERE target_reference = :target_reference AND migration_id = :migration_id"
            ),
            {"target_reference": target_reference, "migration_id": migration_id},
        )
        .mappings()
        .first()
    )


def _validate(record: ExecutionLedgerRecord) -> None:
    if not _TARGET_REFERENCE.fullmatch(record.target_reference):
        raise LedgerRecordError("Execution ledger target reference is invalid.")
    if record.outcome != "succeeded":
        raise LedgerRecordError("Only successful execution records can be appended.")
    if any(
        not value or len(value) > limit or "://" in value
        for value, limit in (
            (record.workflow_id, 128), (record.migration_id, 128),
            (record.approval_decision_id, 128), (record.approver_identity, 320),
            (record.backup_id, 128), (record.execution_identity, 320),
            (record.postgres_version, 64),
        )
    ):
        raise LedgerRecordError("Execution ledger contains an invalid binding value.")
    if any(
        not _CHECKSUM.fullmatch(value)
        for value in (
            record.artifact_checksum, record.report_checksum, record.evidence_fingerprint,
            record.backup_checksum, record.baseline_schema_fingerprint,
            record.resulting_schema_fingerprint,
        )
    ):
        raise LedgerRecordError("Execution ledger checksum binding is invalid.")


def _raise_existing_binding(record: ExecutionLedgerRecord, existing: object) -> None:
    expected = {
        "workflow_id": record.workflow_id,
        "migration_id": record.migration_id,
        "artifact_checksum": record.artifact_checksum,
        "report_checksum": record.report_checksum,
        "evidence_fingerprint": record.evidence_fingerprint,
        "approval_decision_id": record.approval_decision_id,
        "approver_identity": record.approver_identity,
        "backup_id": record.backup_id,
        "backup_checksum": record.backup_checksum,
        "baseline_schema_fingerprint": record.baseline_schema_fingerprint,
        "resulting_schema_fingerprint": record.resulting_schema_fingerprint,
        "execution_identity": record.execution_identity,
        "postgres_version": record.postgres_version,
        "outcome": record.outcome,
    }
    if any(existing[field] != value for field, value in expected.items()):  # type: ignore[index]
        raise LedgerBindingConflict("A conflicting successful migration binding already exists.")
    raise LedgerDuplicateExecution("This target migration already has a successful ledger record.")
