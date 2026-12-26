"""Reconciliation audit persistence helper.

Provides a single function :func:`record_reconciliation_audit` that inserts a row
into the ``schemapilot_audit.reconciliation_audit`` table.  The function is
intended to be used by the Phase 10J FastAPI endpoint after the reconciliation
logic has determined an :class:`~app.services.reconciliation.ExecutionOutcome`.

The implementation mirrors the existing ledger insertion pattern – it uses a
plain ``INSERT`` with ``RETURNING event_id`` and relies on the ``reject_audit_mutation``
trigger defined in the migration to enforce append‑only semantics.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.reconciliation import ExecutionOutcome


def record_reconciliation_audit(
    *,
    db: Session,
    workflow_id: str,
    target_reference: str,
    migration_id: str,
    execution_identity: str | None = None,
    actor_identity: str,
    outcome: ExecutionOutcome,
    reason: str | None = None,
) -> int:
    """Insert an audit event.

    Parameters
    ----------
    db: Session
        Active SQLAlchemy session (managed by FastAPI ``get_db``).
    workflow_id, target_reference, migration_id: str
        Identifiers that tie the audit entry to the original execution request.
    execution_identity: str | None
        Optional identifier of the specific execution attempt (may be ``None``).
    actor_identity: str
        Authenticated principal identity performing the reconciliation request.
    outcome: ExecutionOutcome
        The reconciliation result.
    reason: str | None
        Human‑readable or coded reason for the outcome.

    Returns
    -------
    int
        The generated ``event_id`` of the audit row.
    """
    # Basic validation – leverage the same constraints as the SQL table.
    if not workflow_id or not target_reference or not migration_id:
        raise ValueError("workflow_id, target_reference and migration_id are required")
    if not actor_identity:
        raise ValueError("actor_identity is required")

    insert_sql = text(
        """
        INSERT INTO schemapilot_audit.reconciliation_audit (
            workflow_id,
            target_reference,
            migration_id,
            execution_identity,
            actor_identity,
            result_status,
            reason_code
        ) VALUES (
            :workflow_id,
            :target_reference,
            :migration_id,
            :execution_identity,
            :actor_identity,
            :result_status,
            :reason_code
        ) RETURNING event_id
        """
    )
    params = {
        "workflow_id": workflow_id,
        "target_reference": target_reference,
        "migration_id": migration_id,
        "execution_identity": execution_identity,
        "actor_identity": actor_identity,
        "result_status": outcome.value,
        "reason_code": reason or "",
    }
    # Execute within the same transaction context the caller provides.
    result = db.execute(insert_sql, params)
    event_id = result.scalar_one()
    return int(event_id)
