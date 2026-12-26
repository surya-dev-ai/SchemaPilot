"""Temporary Phase 7E browser-test API with SQLite and synthetic identities only.

This module is started only by the dedicated Playwright config. It is not
included by the production application and must never be deployed.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, update

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "backend" / "tests"))

from app.api import workflows as workflow_api  # noqa: E402
from app.core.config import Settings  # noqa: E402
from app.db.models import Base, MigrationWorkflow  # noqa: E402
from app.main import create_app  # noqa: E402
from app.schemas.domain import ColumnSnapshot, SchemaSnapshot, TableSnapshot  # noqa: E402
from app.services.migration_generator import generate_migration  # noqa: E402
from app.services.report_service import build_safety_report  # noqa: E402
from app.services.risk_engine import assess_risk  # noqa: E402
from app.services.workflow_store import persist_workflow  # noqa: E402
from test_workflow_store import _principal, _proposal, _rollback  # noqa: E402


def _settings(database_url: str) -> Settings:
    return Settings(
        _env_file=None,
        app_database_url=database_url,
        sandbox_database_url=None,
        demo_database_url=None,
        target_database_url=None,
        target_execution_enabled=False,
        allow_app_migrations=False,
        auth_required=True,
        oidc_metadata_url="https://identity.example.test/.well-known/openid-configuration",
        oidc_client_id="phase7e-synthetic-client",
        oidc_client_secret="phase7e-synthetic-test-only-secret",
        oidc_redirect_uri="http://127.0.0.1:8789/api/v1/auth/callback",
        auth_frontend_url="http://127.0.0.1:5179",
        auth_session_secret="phase-seven-e-browser-harness-secret-000001",
        auth_cookie_secure=False,
        auth_admin_roles="admin",
        auth_engineer_roles="engineer",
        auth_approver_roles="approver",
        auth_viewer_roles="viewer",
        auth_team_groups="team",
        cors_origins="http://127.0.0.1:5179",
    )


def _snapshot() -> SchemaSnapshot:
    return SchemaSnapshot(
        source_id="bookstore-demo",
        database_name="synthetic-browser-fixture",
        schema_name="bookstore",
        fingerprint="fingerprint-1",
        tables=[
            TableSnapshot(
                id="bookstore.users",
                schema_name="bookstore",
                name="users",
                columns=[
                    ColumnSnapshot(
                        id="bookstore.users.id",
                        name="id",
                        ordinal_position=1,
                        data_type="text",
                        udt_name="text",
                        nullable=False,
                        identity="none",
                        generated="never",
                    )
                ],
                constraints=[],
                indexes=[],
            )
        ],
        dependencies=[],
    )


def build_harness():
    # Windows may redirect the system temp directory into a sandboxed AppData
    # location. Keep this uniquely named test-only SQLite runtime beside the
    # backend so the local harness can write to it reliably.
    runtime = Path(
        tempfile.mkdtemp(prefix=".phase7e-runtime-", dir=ROOT / "backend")
    )
    artifact_directory = runtime / "artifacts"
    artifact_directory.mkdir()
    database_url = f"sqlite+pysqlite:///{runtime / 'review.sqlite3'}"
    settings = _settings(database_url)
    engine = create_engine(database_url)
    Base.metadata.create_all(engine)
    workflow_api.ARTIFACTS_DIR = artifact_directory
    snapshot = _snapshot()
    fixtures: dict[str, dict[str, str]] = {}

    for name, column in (
        ("approve", "nickname"),
        ("reject", "bio"),
        ("admin", "tagline"),
        ("engineer", "label"),
        ("unauthenticated", "alias"),
        ("missing_package", "note"),
        ("corrupt_package", "caption"),
        ("report_mismatch", "description"),
        ("ineligible", "locale"),
        ("stale", "timezone_name"),
    ):
        proposal = _proposal()
        operation = proposal.operations[0].model_copy(
            update={"column": column, "summary": f"Add nullable text column {column} to users."}
        )
        proposal = proposal.model_copy(
            update={
                "request": f"Add a nullable text column called {column} to users.",
                "summary": f"Add nullable text column {column} to users.",
                "operations": [operation],
            }
        )
        assessment = assess_risk(snapshot, proposal)
        artifact = generate_migration(snapshot, proposal, assessment, artifact_directory)
        rollback = _rollback().model_copy(
            update={
                "migration_id": artifact.migration_id,
                "artifact_checksum": artifact.checksum,
                "upgrade": _rollback().upgrade.model_copy(
                    update={
                        "migration_id": artifact.migration_id,
                        "artifact_checksum": artifact.checksum,
                    }
                ),
            }
        )
        report = build_safety_report(
            proposal,
            assessment,
            artifact,
            rollback,
            artifact_matches=True,
        )
        if name == "ineligible":
            report = report.model_copy(
                update={
                    "eligible_for_review": False,
                    "blocking_reasons": ["Synthetic test fixture is blocked."],
                }
            )
        detail = persist_workflow(
            settings,
            proposal=proposal,
            assessment=assessment,
            report=report,
            rollback=rollback,
            principal=_principal("synthetic-engineer-owner", ("engineer",)),
            visibility="shared",
            engine=engine,
        )
        fixtures[name] = {
            "workflow_id": detail.id,
            "migration_id": detail.migration_id,
            "upgrade_sql": artifact.sql_preview,
            "downgrade_sql": artifact.downgrade_sql,
            "artifact_checksum": artifact.checksum,
            "report_checksum": detail.report_checksum,
            "evidence_fingerprint": detail.evidence_fingerprint,
        }
        if name == "missing_package":
            (artifact_directory / f"{artifact.migration_id}.json").unlink(missing_ok=True)
            (artifact_directory / f"{artifact.migration_id}.py").unlink(missing_ok=True)
        elif name == "corrupt_package":
            artifact_path = artifact_directory / f"{artifact.migration_id}.json"
            body = json.loads(artifact_path.read_text(encoding="utf-8"))
            body["sql_preview"] += "-- tampered in isolated test fixture\n"
            artifact_path.write_text(json.dumps(body), encoding="utf-8")
        elif name == "report_mismatch":
            with engine.begin() as connection:
                connection.execute(
                    update(MigrationWorkflow)
                    .where(MigrationWorkflow.id == detail.id)
                    .values(report_checksum="sha256:fixture-report-mismatch")
                )
        elif name == "stale":
            with engine.begin() as connection:
                connection.execute(
                    update(MigrationWorkflow)
                    .where(MigrationWorkflow.id == detail.id)
                    .values(report_stale=True, eligible_for_review=False, state="blocked")
                )

    app = create_app(settings)

    # These routes exist only in this short-lived test application. The
    # production app has no synthetic login or identity injection route.
    @app.get("/__phase7e__/ready")
    def ready() -> dict[str, bool]:
        return {
            "ready": True,
            "sqlite_only": True,
            "target_execution_enabled": settings.target_execution_enabled,
            "allow_app_migrations": settings.allow_app_migrations,
        }

    @app.get("/__phase7e__/fixtures")
    def get_fixtures() -> dict[str, Any]:
        return fixtures

    @app.get("/__phase7e__/session/{role}")
    def install_synthetic_identity(role: str, request: Request) -> dict[str, str]:
        if role not in {"approver", "admin", "engineer", "viewer"}:
            return {"error": "unsupported_test_role"}
        identity = f"synthetic-{role}-browser-reviewer"
        token = f"phase7e-csrf-{role}-token-for-isolated-test"
        request.session["user"] = {
            "identity": identity,
            "email": f"{identity}@example.test",
            "name": identity,
            "roles": [role],
            "groups": ["team"],
        }
        request.session["csrf_token"] = token
        return {"csrf_token": token}

    app.state.phase7e_runtime = runtime
    app.state.phase7e_engine = engine
    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8789)
    args = parser.parse_args()
    import uvicorn

    uvicorn.run(build_harness(), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
