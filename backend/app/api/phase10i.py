"""Authenticated persistence probes available only in the isolated Phase 10I stack."""

from __future__ import annotations

import json
import uuid

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.models import Phase10IProbeWorkflow
from app.db.session import create_app_engine
from app.services.auth import require_engineer

router = APIRouter(prefix="/phase10i/probe", tags=["phase10i-test"])


class ProbeWorkflowCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(pattern=r"^[a-z0-9-]{1,64}$")


@router.post("/workflows")
def create_probe_workflow(body: ProbeWorkflowCreate, request: Request) -> dict[str, str]:
    principal = require_engineer(request)
    if principal is None:
        raise HTTPException(status_code=401, detail={"error": "authentication_required"})
    settings = request.app.state.settings
    if not settings.phase10i_integration_test or not settings.authentication_available:
        raise HTTPException(status_code=404, detail={"error": "not_found"})

    record = Phase10IProbeWorkflow(
        id=str(uuid.uuid4()),
        run_id=body.run_id,
        owner_identity=principal.identity,
        payload=json.dumps(
            {"kind": "phase10i-container-probe", "run_id": body.run_id},
            sort_keys=True,
        ),
    )
    workflow_id = record.id
    run_id = record.run_id
    engine = create_app_engine(settings)
    try:
        with Session(engine) as session:
            session.add(record)
            session.commit()
        return {"workflow_id": workflow_id, "run_id": run_id}
    except IntegrityError:
        raise HTTPException(status_code=409, detail={"error": "probe_workflow_conflict"}) from None
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail={"error": "app_database_unavailable"}) from None
    finally:
        engine.dispose()


@router.get("/workflows/{workflow_id}")
def read_probe_workflow(workflow_id: str, request: Request) -> dict[str, str]:
    principal = require_engineer(request)
    if principal is None:
        raise HTTPException(status_code=401, detail={"error": "authentication_required"})
    settings = request.app.state.settings
    if not settings.phase10i_integration_test or not settings.authentication_available:
        raise HTTPException(status_code=404, detail={"error": "not_found"})
    engine = create_app_engine(settings)
    try:
        with Session(engine) as session:
            record = session.scalar(
                select(Phase10IProbeWorkflow).where(
                    Phase10IProbeWorkflow.id == workflow_id,
                    Phase10IProbeWorkflow.owner_identity == principal.identity,
                )
            )
            if record is None:
                raise HTTPException(status_code=404, detail={"error": "workflow_not_found"})
            return {
                "workflow_id": record.id,
                "run_id": record.run_id,
                "owner_identity": record.owner_identity,
                "payload": record.payload,
            }
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail={"error": "app_database_unavailable"}) from None
    finally:
        engine.dispose()
