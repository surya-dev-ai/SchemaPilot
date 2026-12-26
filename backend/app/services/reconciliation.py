"""Post-execution reconciliation for uncertain or interrupted target applies."""

from __future__ import annotations

import enum
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from app.services.target_execution_ledger import (
    ExecutionLedgerEntry,
    ExecutionLedgerRecord,
    find_execution_record,
)
from app.services.target_inspector import TargetInspector


class ExecutionOutcome(enum.Enum):
    RECONCILED_COMMITTED = "reconciled_committed"
    RECONCILED_NOT_COMMITTED = "reconciled_not_committed"
    MANUAL_INTERVENTION = "manual_intervention"


@dataclass
class ReconciliationResult:
    outcome: ExecutionOutcome
    ledger_entry: ExecutionLedgerEntry | None = None
    reason: str | None = None


def _ledger_from_row(row: Any) -> ExecutionLedgerRecord | None:
    if row is None:
        return None
    return ExecutionLedgerRecord(
        target_reference=str(row["target_reference"]),
        workflow_id=str(row["workflow_id"]),
        migration_id=str(row["migration_id"]),
        artifact_checksum=str(row["artifact_checksum"]),
        report_checksum=str(row["report_checksum"]),
        evidence_fingerprint=str(row["evidence_fingerprint"]),
        approval_decision_id=str(row["approval_decision_id"]),
        approver_identity=str(row["approver_identity"]),
        backup_id=str(row["backup_id"]),
        backup_checksum=str(row["backup_checksum"]),
        baseline_schema_fingerprint=str(row["baseline_schema_fingerprint"]),
        resulting_schema_fingerprint=str(row["resulting_schema_fingerprint"]),
        execution_identity=str(row["execution_identity"]),
        postgres_version=str(row["postgres_version"]),
        outcome=str(row["outcome"]),
    )


def _fetch_ledger_entry(
    db: Session | Connection,
    *,
    target_reference: str,
    migration_id: str,
) -> ExecutionLedgerRecord | None:
    connection = db if isinstance(db, Connection) else db.connection()
    row = find_execution_record(
        connection,
        target_reference=target_reference,
        migration_id=migration_id,
    )
    return _ledger_from_row(row)


def reconcile_execution(
    *,
    db: Session | Connection | None = None,
    target_reference: str,
    workflow_id: str,
    migration_id: str,
    execution_identity: str | None = None,
    baseline_schema_fingerprint: str | None = None,
    inspect_snapshot: Callable[[str], Any] | None = None,
    fetch_ledger: Callable[..., ExecutionLedgerRecord | None] | None = None,
) -> ReconciliationResult:
    """Reconcile a previously attempted execution against ledger + target fingerprint.

    Outcomes:
    - RECONCILED_COMMITTED: succeeded ledger and target matches resulting fingerprint
    - RECONCILED_NOT_COMMITTED: target matches a known baseline and there is no
      succeeded ledger
    - MANUAL_INTERVENTION: fingerprints disagree or baseline is unknown
    """
    del workflow_id  # Bound by caller; ledger uniqueness is target+migration.

    if inspect_snapshot is None:
        target_snapshot = TargetInspector(target_reference).inspect_target()
    else:
        target_snapshot = inspect_snapshot(target_reference)
    current = getattr(target_snapshot, "schema_fingerprint", None)
    if not isinstance(current, str) or not current:
        return ReconciliationResult(
            outcome=ExecutionOutcome.MANUAL_INTERVENTION,
            reason="Target schema fingerprint is unavailable",
        )

    if fetch_ledger is not None:
        ledger_entry = fetch_ledger(
            target_reference=target_reference,
            migration_id=migration_id,
            execution_identity=execution_identity,
        )
    else:
        if db is None:
            raise ValueError("db or fetch_ledger is required")
        ledger_entry = _fetch_ledger_entry(
            db,
            target_reference=target_reference,
            migration_id=migration_id,
        )
        if (
            execution_identity
            and ledger_entry is not None
            and ledger_entry.execution_identity != execution_identity
        ):
            ledger_entry = None

    if ledger_entry is not None and ledger_entry.outcome == "succeeded":
        if ledger_entry.resulting_schema_fingerprint == current:
            return ReconciliationResult(
                outcome=ExecutionOutcome.RECONCILED_COMMITTED,
                ledger_entry=ledger_entry,
            )
        return ReconciliationResult(
            outcome=ExecutionOutcome.MANUAL_INTERVENTION,
            ledger_entry=ledger_entry,
            reason="Target schema fingerprint differs from ledger resulting fingerprint",
        )

    baseline = None
    if ledger_entry is not None:
        baseline = ledger_entry.baseline_schema_fingerprint
    elif baseline_schema_fingerprint:
        baseline = baseline_schema_fingerprint

    if baseline and baseline == current:
        return ReconciliationResult(
            outcome=ExecutionOutcome.RECONCILED_NOT_COMMITTED,
            ledger_entry=ledger_entry,
        )

    if baseline is None:
        return ReconciliationResult(
            outcome=ExecutionOutcome.MANUAL_INTERVENTION,
            ledger_entry=ledger_entry,
            reason="Baseline schema fingerprint is required to reconcile without a success ledger",
        )

    return ReconciliationResult(
        outcome=ExecutionOutcome.MANUAL_INTERVENTION,
        ledger_entry=ledger_entry,
        reason="Target schema fingerprint differs from baseline",
    )
