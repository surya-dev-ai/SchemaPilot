"""Phase 7D RED contracts for loading the exact saved review package."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from app.db.models import Base, MigrationWorkflow
from app.main import create_app
from app.schemas.artifacts import MigrationArtifact
from app.services.sandbox_manager import SandboxRejected
from app.services.workflow_store import persist_workflow
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, update

from test_workflow_review_phase7 import _api_settings
from test_workflow_store import _artifact, _eligible_bundle, _principal


@pytest.fixture
def package_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'package-api.db'}"
    settings = _api_settings(database_url)
    engine = create_engine(database_url)
    Base.metadata.create_all(engine)
    proposal, assessment, report, rollback = _eligible_bundle()
    workflow = persist_workflow(
        settings,
        proposal=proposal,
        assessment=assessment,
        report=report,
        rollback=rollback,
        principal=_principal("engineer-owner", ("engineer",)),
        visibility="shared",
        engine=engine,
    )
    artifact = _artifact()
    loaded: list[tuple[Path, str]] = []

    def loader(directory: Path, migration_id: str) -> MigrationArtifact:
        loaded.append((directory, migration_id))
        return artifact

    from app.api import workflows as workflow_api

    monkeypatch.setattr(workflow_api, "load_verified_artifact", loader)
    app = create_app(settings)

    @app.get("/__phase7_test__/package-session/{role}")
    def install_session(role: str, request: Request) -> dict[str, str]:
        request.session["user"] = {
            "identity": f"synthetic-{role}-reviewer",
            "roles": [role],
            "groups": ["team"],
        }
        request.session["csrf_token"] = "synthetic-phase7d-csrf-token"
        return {"csrf_token": "synthetic-phase7d-csrf-token"}

    with TestClient(app) as client:
        yield client, workflow, artifact, loaded, engine
    engine.dispose()


def _package_get(client: TestClient, workflow_id: str, role: str | None = "engineer"):
    headers: dict[str, str] = {}
    if role is not None:
        client.get(f"/__phase7_test__/package-session/{role}")
    return client.get(
        f"/api/v1/workflows/{workflow_id}/package",
        headers=headers,
    )


def test_package_route_returns_exact_verified_artifact_bound_to_workflow(
    package_api: Any,
) -> None:
    client, workflow, artifact, loaded, _engine = package_api
    response = _package_get(client, workflow.id)

    assert response.status_code == 200
    body = response.json()
    assert body["workflow_id"] == workflow.id
    assert body["migration_id"] == workflow.migration_id
    assert body["artifact_id"] == artifact.migration_id
    assert body["artifact_checksum"] == workflow.artifact_checksum
    assert body["report_checksum"] == workflow.report_checksum
    assert body["upgrade_sql"] == artifact.sql_preview
    assert body["downgrade_sql"] == artifact.downgrade_sql
    assert body["alembic_source"] == artifact.alembic_source
    assert loaded[-1][1] == workflow.migration_id


def test_missing_saved_artifact_returns_safe_not_found(package_api: Any, monkeypatch) -> None:
    client, workflow, _artifact, _loaded, _engine = package_api
    from app.api import workflows as workflow_api

    def missing(_directory: Path, _migration_id: str):
        raise SandboxRejected("artifact_not_found", "The artifact record was not found.")

    monkeypatch.setattr(workflow_api, "load_verified_artifact", missing)
    response = _package_get(client, workflow.id)
    assert response.status_code == 404
    assert response.json()["detail"]["error"] == "migration_artifact_not_found"
    assert "sqlite" not in response.text.lower()


@pytest.mark.parametrize(
    "artifact_update",
    [
        {"migration_id": "spffffffffffff"},
        {"checksum": "sha256:other-artifact"},
        {"source_id": "other-source"},
    ],
)
def test_mismatched_artifact_is_not_returned_as_trusted(
    package_api: Any,
    monkeypatch: pytest.MonkeyPatch,
    artifact_update: dict[str, str],
) -> None:
    client, workflow, artifact, _loaded, _engine = package_api
    from app.api import workflows as workflow_api

    monkeypatch.setattr(
        workflow_api,
        "load_verified_artifact",
        lambda _directory, _migration_id: artifact.model_copy(update=artifact_update),
    )
    response = _package_get(client, workflow.id)
    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "package_artifact_mismatch"


def test_corrupt_artifact_is_rejected_without_partial_package(
    package_api: Any, monkeypatch
) -> None:
    client, workflow, _artifact, _loaded, _engine = package_api
    from app.api import workflows as workflow_api

    def corrupt(_directory: Path, _migration_id: str):
        raise SandboxRejected("checksum_mismatch", "The artifact checksum is invalid.")

    monkeypatch.setattr(workflow_api, "load_verified_artifact", corrupt)
    response = _package_get(client, workflow.id)
    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "artifact_integrity_failed"


def test_package_route_requires_authenticated_workflow_access(package_api: Any) -> None:
    client, workflow, _artifact, loaded, _engine = package_api
    response = _package_get(client, workflow.id, role=None)
    assert response.status_code == 401
    assert response.json()["detail"]["error"] == "authentication_required"
    assert loaded == []


def test_package_route_does_not_load_artifact_for_unknown_workflow(package_api: Any) -> None:
    client, _workflow, _artifact, loaded, _engine = package_api
    response = _package_get(client, "../../outside-artifacts")
    assert response.status_code == 404
    assert loaded == []


def test_package_route_hides_private_workflow_from_non_owner(package_api: Any) -> None:
    client, workflow, _artifact, loaded, engine = package_api
    with engine.begin() as connection:
        connection.execute(
            update(MigrationWorkflow)
            .where(MigrationWorkflow.id == workflow.id)
            .values(visibility="private", owner_identity="private-owner")
        )
    response = _package_get(client, workflow.id)
    assert response.status_code == 404
    assert response.json()["detail"]["error"] == "workflow_not_found"
    assert loaded == []
