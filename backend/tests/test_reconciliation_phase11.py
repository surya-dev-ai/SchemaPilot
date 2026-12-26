"""Phase 11 reconciliation unit tests. No live target connections."""

from __future__ import annotations

from types import SimpleNamespace

from app.services.reconciliation import ExecutionOutcome, reconcile_execution
from app.services.target_execution_ledger import ExecutionLedgerRecord


def _snapshot(fingerprint: str) -> SimpleNamespace:
    return SimpleNamespace(schema_fingerprint=fingerprint)


def _ledger(
    *, outcome: str, baseline: str = "baseline", resulting: str = "after"
) -> ExecutionLedgerRecord:
    return ExecutionLedgerRecord(
        target_reference="target_abcdefghijklmnop",
        workflow_id="wf-1",
        migration_id="sp0123456789ab",
        artifact_checksum="sha256:" + ("a" * 64),
        report_checksum="sha256:" + ("b" * 64),
        evidence_fingerprint="sha256:" + ("c" * 64),
        approval_decision_id="decision-1",
        approver_identity="approver@example.com",
        backup_id="backup-1",
        backup_checksum="sha256:" + ("d" * 64),
        baseline_schema_fingerprint=baseline,
        resulting_schema_fingerprint=resulting,
        execution_identity="exec-1",
        postgres_version="16.0",
        outcome=outcome,
    )


def test_reconcile_committed_when_ledger_succeeded_and_fingerprints_match() -> None:
    ledger = _ledger(outcome="succeeded")
    result = reconcile_execution(
        target_reference=ledger.target_reference,
        workflow_id=ledger.workflow_id,
        migration_id=ledger.migration_id,
        inspect_snapshot=lambda _ref: _snapshot("after"),
        fetch_ledger=lambda **_kwargs: ledger,
    )
    assert result.outcome == ExecutionOutcome.RECONCILED_COMMITTED


def test_reconcile_manual_when_success_ledger_mismatches_target() -> None:
    ledger = _ledger(outcome="succeeded")
    result = reconcile_execution(
        target_reference=ledger.target_reference,
        workflow_id=ledger.workflow_id,
        migration_id=ledger.migration_id,
        inspect_snapshot=lambda _ref: _snapshot("drifted"),
        fetch_ledger=lambda **_kwargs: ledger,
    )
    assert result.outcome == ExecutionOutcome.MANUAL_INTERVENTION


def test_reconcile_not_committed_when_no_ledger_and_baseline_matches() -> None:
    result = reconcile_execution(
        target_reference="target_abcdefghijklmnop",
        workflow_id="wf-1",
        migration_id="sp0123456789ab",
        baseline_schema_fingerprint="baseline",
        inspect_snapshot=lambda _ref: _snapshot("baseline"),
        fetch_ledger=lambda **_kwargs: None,
    )
    assert result.outcome == ExecutionOutcome.RECONCILED_NOT_COMMITTED


def test_reconcile_manual_when_no_ledger_and_baseline_missing() -> None:
    result = reconcile_execution(
        target_reference="target_abcdefghijklmnop",
        workflow_id="wf-1",
        migration_id="sp0123456789ab",
        inspect_snapshot=lambda _ref: _snapshot("baseline"),
        fetch_ledger=lambda **_kwargs: None,
    )
    assert result.outcome == ExecutionOutcome.MANUAL_INTERVENTION
    assert result.reason is not None
    assert "Baseline" in result.reason


def test_reconcile_not_committed_uses_failed_ledger_baseline() -> None:
    ledger = _ledger(outcome="failed")
    result = reconcile_execution(
        target_reference=ledger.target_reference,
        workflow_id=ledger.workflow_id,
        migration_id=ledger.migration_id,
        inspect_snapshot=lambda _ref: _snapshot("baseline"),
        fetch_ledger=lambda **_kwargs: ledger,
    )
    assert result.outcome == ExecutionOutcome.RECONCILED_NOT_COMMITTED
