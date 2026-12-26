"""PostgreSQL integration coverage for Phase 10D target preflight.

These tests use only the explicitly provisioned ``schemapilot_phase10e``
database. They never connect to the configured application, demo, sandbox, or
target databases. The target configuration and artifact-file boundary are
controlled test doubles; workflow and approval persistence remain real.
"""

from __future__ import annotations

import hashlib
import os
import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from app.core import config as app_config
from app.core.config import Settings
from app.db.models import ApprovalRecord, MigrationWorkflow, WorkflowReviewDecision
from app.main import create_app
from app.services.auth import AuthenticatedPrincipal
from app.services.workflow_store import (
    get_target_execution_context,
    persist_workflow,
)
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session

from test_workflow_store import _eligible_bundle

DATABASE_URL_ENV = "SCHEMAPILOT_PHASE10E_TEST_DATABASE_URL"
EXPECTED_DB_NAME = "schemapilot_phase10e"
EXPECTED_DB_PORT = 58864
EXPECTED_ALEMBIC_HEAD = "20261104_0003"
TARGET_IDENTITY = "phase10e-synthetic-target-identity"
OTHER_TARGET_IDENTITY = "phase10e-other-synthetic-target-identity"
UNREACHABLE_TARGET_URL = (
    "postgresql+psycopg://phase10e_test_inspector@127.0.0.1:59999/"
    "phase10e_unreachable_target"
)


def _database_url() -> str:
    value = os.environ.get(DATABASE_URL_ENV)
    if not value:
        pytest.skip(f"Set {DATABASE_URL_ENV} for the disposable PostgreSQL Phase 10E suite.")
    parsed = make_url(value)
    assert parsed.drivername == "postgresql+psycopg", "Phase 10E requires the psycopg driver."
    assert parsed.host == "127.0.0.1", "Phase 10E PostgreSQL must be loopback-only."
    assert parsed.port == EXPECTED_DB_PORT, "Unexpected Phase 10E database port."
    assert parsed.database == EXPECTED_DB_NAME, "Unexpected Phase 10E database name."
    return value


def _upgrade_dedicated_database(database_url: str) -> None:
    backend_root = Path(__file__).resolve().parents[1]
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("script_location", str(backend_root / "alembic"))
    # Keep the application migration flag false. The test-only override passes
    # Alembic the URL that was validated as the disposable Phase 10E database.
    with patch.object(
        app_config,
        "require_app_migration_database",
        return_value=database_url,
    ):
        command.upgrade(config, "head")


@pytest.fixture(scope="module")
def pg_engine() -> Engine:
    database_url = _database_url()
    engine = create_engine(
        database_url,
        pool_size=10,
        max_overflow=0,
        pool_timeout=10,
        pool_pre_ping=True,
        connect_args={"connect_timeout": 5},
    )
    try:
        # Validate database name and PostgreSQL major version before invoking
        # Alembic or allowing the application persistence layer to use it.
        with engine.connect() as connection:
            database, server_version = connection.execute(
                text("SELECT current_database(), current_setting('server_version')")
            ).one()
        assert database == EXPECTED_DB_NAME
        assert server_version.startswith("16."), "Phase 10E requires PostgreSQL 16."
        _upgrade_dedicated_database(database_url)
        yield engine
    finally:
        engine.dispose()


def _settings(database_url: str | None = None) -> Settings:
    url = database_url or _database_url()
    return Settings(
        _env_file=None,
        app_database_url=url,
        demo_database_url=None,
        sandbox_database_url=None,
        target_database_url=UNREACHABLE_TARGET_URL,
        target_execution_enabled=False,
        allow_app_migrations=False,
        auth_required=True,
        oidc_metadata_url="https://phase10e.invalid/metadata",
        oidc_client_id="phase10e-test-client",
        oidc_client_secret="phase10e-only-synthetic-secret",
        oidc_redirect_uri="http://127.0.0.1:8888/callback",
        auth_frontend_url="http://127.0.0.1:5179",
        auth_session_secret="phase10e-isolated-test-session-secret-00000001",
        auth_cookie_secure=False,
        auth_admin_roles="admin",
        auth_engineer_roles="engineer",
        auth_approver_roles="approver",
        auth_viewer_roles="viewer",
        auth_team_groups="team",
    )


def _principal(identity: str, roles: tuple[str, ...]) -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        identity=identity,
        scheme="phase10e-test-only",
        roles=roles,
        groups=("team",),
    )


def _store_workflow(engine: Engine, tag: str) -> Any:
    proposal, assessment, report, rollback = _eligible_bundle()
    checksum = "sha256:" + hashlib.sha256(tag.encode("utf-8")).hexdigest()
    request_text = f"{proposal.request} [isolated Phase 10E {tag}]"
    proposal = proposal.model_copy(update={"request": request_text})
    sandbox = (
        report.sandbox.model_copy(update={"artifact_checksum": checksum})
        if report.sandbox is not None
        else None
    )
    report = report.model_copy(
        update={"request": request_text, "artifact_checksum": checksum, "sandbox": sandbox}
    )
    rollback = rollback.model_copy(
        update={
            "artifact_checksum": checksum,
            "upgrade": rollback.upgrade.model_copy(update={"artifact_checksum": checksum}),
        }
    )
    settings = _settings()
    return persist_workflow(
        settings,
        proposal=proposal,
        assessment=assessment,
        report=report,
        rollback=rollback,
        principal=_principal(f"phase10e-owner-{tag}@example.test", ("engineer",)),
        visibility="shared",
        engine=engine,
    )


def _test_app(
    settings: Settings,
    workflow: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    from app.api import workflows as workflow_api

    # These are the only mocked boundaries: target configuration and reading
    # the generated artifact from disk. PostgreSQL workflow/review/approval
    # persistence and the HTTP route itself remain real.
    monkeypatch.setattr(
        workflow_api,
        "validate_target_configuration",
        lambda _settings: SimpleNamespace(expected_identity=TARGET_IDENTITY),
    )
    monkeypatch.setattr(
        workflow_api,
        "load_verified_artifact",
        lambda _directory, migration_id: SimpleNamespace(
            migration_id=migration_id,
            source_id=workflow.source_id,
            checksum=workflow.artifact_checksum,
        ),
    )
    app = create_app(settings)

    @app.get("/__phase10e__/session/{role}")
    def install_synthetic_principal(role: str, request: Request) -> dict[str, str]:
        request.session["user"] = {
            "identity": f"phase10e-{role}@example.test",
            "roles": [role],
            "groups": ["team"],
        }
        request.session["csrf_token"] = "phase10e-isolated-csrf-token"
        return {"csrf_token": "phase10e-isolated-csrf-token"}

    return app


def _client(app: Any) -> TestClient:
    return TestClient(app)


def _sign_in(client: TestClient, role: str = "approver") -> str:
    response = client.get(f"/__phase10e__/session/{role}")
    assert response.status_code == 200
    return response.json()["csrf_token"]


def _review(
    client: TestClient,
    workflow: Any,
    csrf_token: str,
    *,
    decision: str = "approved",
) -> Any:
    body: dict[str, object] = {
        "decision": decision,
        "confirm": True,
        "artifact_checksum": workflow.artifact_checksum,
        "report_checksum": workflow.report_checksum,
        "evidence_fingerprint": workflow.evidence_fingerprint,
    }
    if decision == "rejected":
        body["reason"] = "Phase 10E synthetic rejection for integration coverage."
    return client.post(
        f"/api/v1/workflows/{workflow.id}/review-decision",
        json=body,
        headers={"X-CSRF-Token": csrf_token},
    )


def _legacy_approval(
    client: TestClient,
    workflow: Any,
    csrf_token: str,
    *,
    target_identity: str = TARGET_IDENTITY,
) -> Any:
    return client.post(
        f"/api/v1/workflows/{workflow.id}/approvals",
        json={"target_identity": target_identity, "confirm": True},
        headers={"X-CSRF-Token": csrf_token},
    )


def _preflight(client: TestClient, workflow: Any) -> Any:
    return client.get(
        f"/api/v1/workflows/{workflow.id}/target-execution-preflight"
    )


def _assert_preflight_only(response: Any) -> None:
    assert response.status_code == 200
    payload = response.json()
    assert payload["target_execution_enabled"] is False
    assert payload["migration_applied"] is False
    assert payload["execution_performed"] is False


def test_a_dedicated_postgresql_database_reaches_current_alembic_head(
    pg_engine: Engine,
) -> None:
    backend_root = Path(__file__).resolve().parents[1]
    scripts = ScriptDirectory(str(backend_root / "alembic"))
    with pg_engine.connect() as connection:
        assert MigrationContext.configure(connection).get_current_revision() == (
            EXPECTED_ALEMBIC_HEAD
        )
    assert scripts.get_current_head() == EXPECTED_ALEMBIC_HEAD


@pytest.mark.parametrize("role", ["approver", "admin"])
def test_b_persisted_approved_workflow_satisfies_preflight_without_execution(
    pg_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    role: str,
) -> None:
    workflow = _store_workflow(pg_engine, f"approved-{role}-{uuid.uuid4().hex}")
    app = _test_app(_settings(), workflow, monkeypatch)
    with _client(app) as client:
        csrf = _sign_in(client, role)
        review = _review(client, workflow, csrf)
        assert review.status_code == 200, review.text
        approval = _legacy_approval(client, workflow, csrf)
        assert approval.status_code == 200, approval.text

        response = _preflight(client, workflow)

    _assert_preflight_only(response)
    assert response.json()["preflight_status"] == "satisfied"
    assert response.json()["rejection_code"] is None
    assert TARGET_IDENTITY not in response.text


def test_c_persisted_rejected_review_decision_blocks_preflight(
    pg_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = _store_workflow(pg_engine, f"rejected-{uuid.uuid4().hex}")
    app = _test_app(_settings(), workflow, monkeypatch)
    with _client(app) as client:
        csrf = _sign_in(client)
        rejected = _review(client, workflow, csrf, decision="rejected")
        assert rejected.status_code == 200, rejected.text
        response = _preflight(client, workflow)

    _assert_preflight_only(response)
    assert response.json()["preflight_status"] == "blocked"
    assert response.json()["rejection_code"] == "approval_rejected"


def test_d_legacy_target_approval_without_review_does_not_satisfy_preflight(
    pg_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = _store_workflow(pg_engine, f"legacy-only-{uuid.uuid4().hex}")
    app = _test_app(_settings(), workflow, monkeypatch)
    with _client(app) as client:
        csrf = _sign_in(client)
        approval = _legacy_approval(client, workflow, csrf)
        assert approval.status_code == 200, approval.text
        response = _preflight(client, workflow)

    _assert_preflight_only(response)
    assert response.json()["preflight_status"] == "blocked"
    assert response.json()["rejection_code"] == "approval_required"


def test_e_target_specific_approval_for_another_identity_is_blocked(
    pg_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = _store_workflow(pg_engine, f"wrong-target-{uuid.uuid4().hex}")
    app = _test_app(_settings(), workflow, monkeypatch)
    with _client(app) as client:
        csrf = _sign_in(client)
        review = _review(client, workflow, csrf)
        assert review.status_code == 200, review.text
        approval = _legacy_approval(
            client,
            workflow,
            csrf,
            target_identity=OTHER_TARGET_IDENTITY,
        )
        assert approval.status_code == 200, approval.text
        response = _preflight(client, workflow)

    _assert_preflight_only(response)
    assert response.json()["preflight_status"] == "blocked"
    assert response.json()["rejection_code"] == "target_identity_mismatch"


def test_f_stale_persisted_evidence_blocks_preflight(
    pg_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = _store_workflow(pg_engine, f"stale-{uuid.uuid4().hex}")
    app = _test_app(_settings(), workflow, monkeypatch)
    with _client(app) as client:
        csrf = _sign_in(client)
        assert _review(client, workflow, csrf).status_code == 200
        assert _legacy_approval(client, workflow, csrf).status_code == 200

        with Session(pg_engine) as session:
            persisted = session.get(MigrationWorkflow, workflow.id)
            assert persisted is not None
            persisted.report_stale = True
            session.commit()

        response = _preflight(client, workflow)

    _assert_preflight_only(response)
    assert response.json()["preflight_status"] == "blocked"
    assert response.json()["rejection_code"] == "stale_or_ineligible"


def test_g_conflicting_persisted_approval_checksum_blocks_preflight(
    pg_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = _store_workflow(pg_engine, f"conflicting-approval-{uuid.uuid4().hex}")
    app = _test_app(_settings(), workflow, monkeypatch)
    with _client(app) as client:
        csrf = _sign_in(client)
        assert _review(client, workflow, csrf).status_code == 200
        assert _legacy_approval(client, workflow, csrf).status_code == 200

        with Session(pg_engine) as session:
            persisted = session.scalar(
                select(ApprovalRecord).where(ApprovalRecord.workflow_id == workflow.id)
            )
            assert persisted is not None
            persisted.report_checksum = "sha256:conflicting-phase10e-report"
            session.commit()

        response = _preflight(client, workflow)

    _assert_preflight_only(response)
    assert response.json()["preflight_status"] == "blocked"
    assert response.json()["rejection_code"] == "report_checksum_mismatch"


def test_h_persisted_workflow_and_review_survive_engine_restart(
    pg_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = _database_url()
    settings = _settings(database_url)
    workflow = _store_workflow(pg_engine, f"restart-{uuid.uuid4().hex}")
    app = _test_app(settings, workflow, monkeypatch)
    with _client(app) as client:
        csrf = _sign_in(client)
        assert _review(client, workflow, csrf).status_code == 200
        assert _legacy_approval(client, workflow, csrf).status_code == 200

    pg_engine.dispose()
    restarted_engine = create_engine(
        database_url,
        pool_pre_ping=True,
        connect_args={"connect_timeout": 5},
    )
    try:
        persisted = get_target_execution_context(
            settings,
            workflow.id,
            principal=_principal("phase10e-restarted-approver@example.test", ("approver",)),
            engine=restarted_engine,
        )
        assert persisted.review_decision is not None
        assert persisted.review_decision.decision == "approved"
        assert persisted.workflow.id == workflow.id
        with Session(restarted_engine) as session:
            decision = session.scalar(
                select(WorkflowReviewDecision).where(
                    WorkflowReviewDecision.workflow_id == workflow.id
                )
            )
            approval = session.scalar(
                select(ApprovalRecord).where(ApprovalRecord.workflow_id == workflow.id)
            )
        assert decision is not None and decision.decision == "approved"
        assert approval is not None and approval.target_identity == TARGET_IDENTITY

        with _client(_test_app(settings, workflow, monkeypatch)) as client:
            _sign_in(client)
            response = _preflight(client, workflow)
        _assert_preflight_only(response)
        assert response.json()["preflight_status"] == "satisfied"
    finally:
        restarted_engine.dispose()


def test_i_preflight_get_performs_no_sql_writes_or_target_execution(
    pg_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api import workflows as workflow_api
    from app.services import target_inspector

    workflow = _store_workflow(pg_engine, f"read-only-{uuid.uuid4().hex}")
    settings = _settings()
    app = _test_app(settings, workflow, monkeypatch)
    statements: list[str] = []
    connected_databases: list[str | None] = []
    target_config_inputs: list[str | None] = []
    inspection_calls: list[bool] = []

    def validate_synthetic_target(received_settings: Settings) -> SimpleNamespace:
        target_config_inputs.append(received_settings.target_database_url)
        return SimpleNamespace(expected_identity=TARGET_IDENTITY)

    def reject_target_inspection(*_args: Any, **_kwargs: Any) -> None:
        inspection_calls.append(True)
        raise AssertionError("preflight must not invoke target inspection")

    monkeypatch.setattr(workflow_api, "validate_target_configuration", validate_synthetic_target)
    monkeypatch.setattr(target_inspector, "inspect_target", reject_target_inspection)

    def record_statement(
        connection: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        statements.append(statement)
        connected_databases.append(connection.engine.url.database)

    event.listen(Engine, "before_cursor_execute", record_statement)
    try:
        with _client(app) as client:
            csrf = _sign_in(client)
            assert _review(client, workflow, csrf).status_code == 200
            assert _legacy_approval(client, workflow, csrf).status_code == 200
            statements.clear()
            response = _preflight(client, workflow)
    finally:
        event.remove(Engine, "before_cursor_execute", record_statement)

    _assert_preflight_only(response)
    assert response.json()["preflight_status"] == "satisfied"
    assert statements
    assert not any(
        re.match(
            r"\s*(?:INSERT|UPDATE|DELETE|TRUNCATE|CREATE|ALTER|DROP|GRANT|REVOKE)\b",
            sql,
            re.I,
        )
        for sql in statements
    )
    # The placeholder target URL is only passed to the controlled config
    # validator. Every observed database connection belongs to Phase 10E.
    assert settings.target_database_url == UNREACHABLE_TARGET_URL
    assert settings.target_execution_enabled is False
    assert target_config_inputs == [UNREACHABLE_TARGET_URL]
    assert connected_databases
    assert set(connected_databases) == {EXPECTED_DB_NAME}
    assert inspection_calls == []
    # The route list remains preflight-only: no target apply/execute endpoint
    # is registered.
    assert not any(
        "target" in getattr(route, "path", "").lower()
        and any(word in getattr(route, "path", "").lower() for word in ("apply", "execute"))
        for route in app.routes
    )

