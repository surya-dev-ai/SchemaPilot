"""Authenticated read-only inspection of the dedicated migration target."""

from fastapi import APIRouter, HTTPException, Request

from app.services.auth import require_role
from app.services.target_inspector import TargetInspectionError, inspect_target

router = APIRouter(tags=["target"])


@router.get("/target/inspection")
def get_target_inspection(request: Request) -> dict[str, object]:
    settings = request.app.state.settings
    require_role(request, "viewer")
    if not settings.authentication_available:
        raise HTTPException(
            status_code=503,
            detail={"error": "authentication_unavailable"},
        ) from None
    try:
        return inspect_target(settings)
    except TargetInspectionError as exc:
        status = 503 if exc.code == "target_unavailable" else 409
        raise HTTPException(status_code=status, detail={"error": exc.code}) from None
