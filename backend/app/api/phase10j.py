"""FastAPI router for Phase 10J / Phase 11 reconciliation endpoint."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.services.auth import require_api_principal
from app.services.reconciliation import reconcile_execution
from app.services.reconciliation_audit import record_reconciliation_audit
from app.services.target_backup import sanitize_backup_metadata

router = APIRouter(tags=["Phase10J"])


def _redact_reason(reason: str | None) -> str | None:
    """Reuse backup metadata redaction for reconcile reason strings."""

    if reason is None:
        return None
    sanitized = sanitize_backup_metadata({"reason": reason})
    value = sanitized.get("reason")
    return value if isinstance(value, str) else None


@router.post(
    "/reconcile/{workflow_id}",
    status_code=status.HTTP_200_OK,
)
def reconcile_endpoint(
    request: Request,
    workflow_id: str = Path(..., min_length=1, max_length=128),
    target_reference: str = Query(...),
    migration_id: str = Query(...),
    execution_identity: str | None = Query(None),
    baseline_schema_fingerprint: str | None = Query(None),
    db: Session = Depends(get_db),
):
    """Reconcile an execution for a given workflow.

    Query parameters ``target_reference`` and ``migration_id`` identify the ledger
    binding. ``execution_identity`` is optional. ``baseline_schema_fingerprint``
    is required when no ledger row exists.
    """
    principal = require_api_principal(request)
    if principal is None or not principal.identity.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "error": "authentication_required",
                "message": "An authenticated principal is required for reconciliation.",
            },
        )
    actor = principal.identity.strip()

    result = reconcile_execution(
        db=db,
        target_reference=target_reference,
        workflow_id=workflow_id,
        migration_id=migration_id,
        execution_identity=execution_identity,
        baseline_schema_fingerprint=baseline_schema_fingerprint,
    )
    safe_reason = _redact_reason(result.reason)

    record_reconciliation_audit(
        db=db,
        workflow_id=workflow_id,
        target_reference=target_reference,
        migration_id=migration_id,
        execution_identity=execution_identity,
        actor_identity=actor,
        outcome=result.outcome,
        reason=safe_reason,
    )
    db.commit()

    ledger_payload = None
    if result.ledger_entry is not None:
        ledger_payload = {
            "target_reference": result.ledger_entry.target_reference,
            "workflow_id": result.ledger_entry.workflow_id,
            "migration_id": result.ledger_entry.migration_id,
            "outcome": result.ledger_entry.outcome,
            "baseline_schema_fingerprint": result.ledger_entry.baseline_schema_fingerprint,
            "resulting_schema_fingerprint": result.ledger_entry.resulting_schema_fingerprint,
        }

    response = {
        "outcome": result.outcome.value,
        "ledger_entry": ledger_payload,
        "reason": safe_reason,
    }
    return sanitize_backup_metadata(response)
