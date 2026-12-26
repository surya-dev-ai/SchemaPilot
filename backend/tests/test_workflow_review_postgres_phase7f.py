"""PostgreSQL-only Phase 7F verification for review-decision persistence.

Run only against the explicitly provisioned disposable Phase 7F database by
setting SCHEMAPILOT_PHASE7F_TEST_DATABASE_URL in the test process. The fixture
validates the loopback host, port, and database name before connecting.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import uuid
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from app.core import config as app_config
from app.core.config import Settings
from app.db.models import (
    ApprovalRecord,
    AuditEvent,
    WorkflowReviewDecision,
)
from app.main import create_app
from app.services import workflow_store
from app.services.auth import AuthenticatedPrincipal
from app.services.workflow_store import (
    WorkflowStoreError,
    get_workflow,
    persist_workflow,
    record_review_decision,
)
from fastapi import Request
from sqlalchemy import create_engine, event, inspect, select, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from test_workflow_store import _eligible_bundle

DATABASE_URL_ENV = "SCHEMAPILOT_PHASE7F_TEST_DATABASE_URL"
EXPECTED_DB_NAME = "schemapilot_phase7f"
EXPECTED_DB_PORT = 58863
RACE_ITERATIONS = 10


def _database_url() -> str:
    value = os.environ.get(DATABASE_URL_ENV)
    if not value:
        pytest.skip(f"Set {DATABASE_URL_ENV} for the disposable PostgreSQL Phase 7F suite.")
    parsed = make_url(value)
    assert parsed.drivername == "postgresql+psycopg", "Phase 7F requires psycopg PostgreSQL."
    assert parsed.host == "127.0.0.1", "Phase 7F database must be loopback-only."
    assert parsed.port == EXPECTED_DB_PORT, "Unexpected Phase 7F database port."
    assert parsed.database == EXPECTED_DB_NAME, "Unexpected Phase 7F database name."
    return value


def _upgrade_fresh_database(database_url: str) -> None:
    backend_root = Path(__file__).resolve().parents[1]
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("script_location", str(backend_root / "alembic"))

    # Alembic's normal env gate requires ALLOW_APP_MIGRATIONS=true. Keep the
    # application flag false; for this test process only, provide Alembic the
    # validated disposable URL directly and never consult the project .env URL.
    with patch.object(app_config, "require_app_migration_database", return_value=database_url):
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
        with engine.connect() as connection:
            database, version = connection.execute(
                text("SELECT current_database(), current_setting('server_version')")
            ).one()
        assert database == EXPECTED_DB_NAME
        assert version.startswith("16."), "Phase 7F requires PostgreSQL 16."
        _upgrade_fresh_database(database_url)
        yield engine
    finally:
        engine.dispose()


def _settings(database_url: str | None = None) -> Settings:
    url = database_url or _database_url()
    return Settings(
        _env_file=None,
        app_database_url=url,
        sandbox_database_url=None,
        demo_database_url=None,
        target_database_url=None,
        target_execution_enabled=False,
        allow_app_migrations=False,
        auth_required=True,
        oidc_metadata_url="https://phase7f.invalid/metadata",
        oidc_client_id="phase7f-test-client",
        oidc_client_secret="phase7f-only-synthetic-secret",
        oidc_redirect_uri="http://127.0.0.1:8787/callback",
        auth_frontend_url="http://127.0.0.1:5179",
        auth_session_secret="phase7f-isolated-test-session-secret-00000001",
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
        scheme="phase7f-test-only",
        roles=roles,
        groups=("team",),
    )


def _store_workflow(engine: Engine, tag: str) -> Any:
    settings = _settings()
    proposal, assessment, report, rollback = _eligible_bundle()
    checksum = "sha256:" + hashlib.sha256(tag.encode("utf-8")).hexdigest()
    request_text = f"{proposal.request} [isolated Phase 7F {tag}]"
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
    return persist_workflow(
        settings,
        proposal=proposal,
        assessment=assessment,
        report=report,
        rollback=rollback,
        principal=_principal(f"engineer-owner-{tag}", ("engineer",)),
        visibility="shared",
        engine=engine,
    )


def _decision(
    engine: Engine,
    workflow: Any,
    decision: str,
    *,
    reason: str | None = None,
    principal: AuthenticatedPrincipal | None = None,
) -> Any:
    return record_review_decision(
        _settings(),
        workflow.id,
        decision=decision,
        confirm=True,
        artifact_checksum=workflow.artifact_checksum,
        report_checksum=workflow.report_checksum,
        evidence_fingerprint=workflow.evidence_fingerprint,
        reason=reason,
        principal=principal or _principal("phase7f-approver", ("approver",)),
        engine=engine,
    )


@contextmanager
def _synchronize_prechecks(engine: Engine, parties: int = 2) -> Iterator[set[int]]:
    barrier = threading.Barrier(parties, timeout=15)
    backend_pids: set[int] = set()
    pids_lock = threading.Lock()

    def synchronize_empty_decision_select(
        connection: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        normalized = " ".join(statement.lower().split())
        if normalized.startswith("select") and "from workflow_review_decisions" in normalized:
            dbapi_connection = connection.connection.dbapi_connection
            with pids_lock:
                backend_pids.add(dbapi_connection.info.backend_pid)
            barrier.wait()

    event.listen(engine, "after_cursor_execute", synchronize_empty_decision_select)
    try:
        yield backend_pids
    finally:
        event.remove(engine, "after_cursor_execute", synchronize_empty_decision_select)
        if not barrier.broken:
            barrier.abort()


def _attempt(
    engine: Engine,
    workflow: Any,
    decision: str,
    reason: str | None,
) -> tuple[str, Any]:
    try:
        return "success", _decision(engine, workflow, decision, reason=reason)
    except WorkflowStoreError as exc:
        return "conflict", exc.code


def _decision_rows(engine: Engine, workflow_id: str) -> tuple[list[Any], list[Any]]:
    with Session(engine) as session:
        decisions = list(
            session.scalars(
                select(WorkflowReviewDecision).where(
                    WorkflowReviewDecision.workflow_id == workflow_id
                )
            )
        )
        audits = list(
            session.scalars(
                select(AuditEvent).where(
                    AuditEvent.workflow_id == workflow_id,
                    AuditEvent.event_type.in_(("review_approved", "review_rejected")),
                )
            )
        )
    return decisions, audits


def test_a_fresh_postgresql_database_installs_the_full_alembic_chain(pg_engine: Engine) -> None:
    backend_root = Path(__file__).resolve().parents[1]
    scripts = ScriptDirectory(str(backend_root / "alembic"))
    revisions = [revision.revision for revision in reversed(list(scripts.walk_revisions()))]
    assert revisions == ["20261015_0001", "20261029_0002", "20261104_0003"]
    assert scripts.get_current_head() == "20261104_0003"

    with pg_engine.connect() as connection:
        from alembic.runtime.migration import MigrationContext

        assert MigrationContext.configure(connection).get_current_revision() == "20261104_0003"

    inspector = inspect(pg_engine)
    assert "workflow_review_decisions" in inspector.get_table_names()
    review_columns = {
        column["name"] for column in inspector.get_columns("workflow_review_decisions")
    }
    assert "target_identity" not in review_columns
    assert {
        "id",
        "workflow_id",
        "migration_id",
        "decision",
        "artifact_checksum",
        "report_checksum",
        "evidence_fingerprint",
        "reviewer_identity",
        "reason",
        "created_at",
    } <= review_columns

    unique_review = {
        constraint["name"]: constraint["column_names"]
        for constraint in inspector.get_unique_constraints("workflow_review_decisions")
    }
    assert unique_review["uq_review_decision_workflow"] == ["workflow_id"]
    review_fks = inspector.get_foreign_keys("workflow_review_decisions")
    assert any(
        fk["constrained_columns"] == ["workflow_id"]
        and fk["referred_table"] == "migration_workflows"
        for fk in review_fks
    )
    checks = {
        check["name"]: check["sqltext"]
        for check in inspector.get_check_constraints("workflow_review_decisions")
    }
    assert "ck_review_decision_value" in checks
    assert "ck_review_decision_reason" in checks

    legacy_unique = {
        constraint["name"]: constraint["column_names"]
        for constraint in inspector.get_unique_constraints("approval_records")
    }
    assert legacy_unique["uq_approval_binding"] == [
        "workflow_id",
        "artifact_checksum",
        "report_checksum",
        "target_identity",
    ]


@pytest.mark.parametrize(
    ("left_decision", "right_decision"),
    [
        ("approved", "rejected"),
        ("approved", "approved"),
        ("rejected", "rejected"),
    ],
    ids=("approve-vs-reject", "duplicate-approval", "duplicate-rejection"),
)
def test_b_to_d_postgresql_concurrent_decisions_commit_one_row_and_one_audit(
    pg_engine: Engine,
    left_decision: str,
    right_decision: str,
) -> None:
    for iteration in range(RACE_ITERATIONS):
        workflow = _store_workflow(
            pg_engine, f"race-{left_decision}-{right_decision}-{iteration}-{uuid.uuid4().hex}"
        )
        left_reason = (
            "Left reviewer requires another data-loss review."
            if left_decision == "rejected"
            else None
        )
        right_reason = (
            "Right reviewer requires another schema review."
            if right_decision == "rejected"
            else None
        )
        with _synchronize_prechecks(pg_engine) as backend_pids:
            with ThreadPoolExecutor(max_workers=2) as workers:
                futures = (
                    workers.submit(_attempt, pg_engine, workflow, left_decision, left_reason),
                    workers.submit(_attempt, pg_engine, workflow, right_decision, right_reason),
                )
                results = [future.result(timeout=25) for future in futures]

        assert len(backend_pids) == 2, (
            "Concurrent workers must use separate PostgreSQL connections."
        )
        assert Counter(result[0] for result in results) == Counter({"success": 1, "conflict": 1})
        conflict_code = next(result[1] for result in results if result[0] == "conflict")
        assert conflict_code in {"decision_already_recorded", "workflow_terminal"}
        winner = next(result[1] for result in results if result[0] == "success")
        decisions, audits = _decision_rows(pg_engine, workflow.id)
        assert len(decisions) == 1
        assert len(audits) == 1
        assert decisions[0].decision == winner.decision
        assert decisions[0].reviewer_identity == winner.reviewer_identity
        assert audits[0].event_type == f"review_{winner.decision}"
        audit_detail = json.loads(audits[0].detail_json)
        assert audit_detail["review_decision_id"] == decisions[0].id
        assert audit_detail["decision"] == decisions[0].decision
        assert audit_detail["reviewer_identity"] == decisions[0].reviewer_identity
        if winner.decision == "rejected":
            assert decisions[0].reason in {left_reason, right_reason}
            assert audit_detail["reason"] == decisions[0].reason


def test_e_postgresql_unique_constraint_rejects_direct_duplicate_insert(pg_engine: Engine) -> None:
    workflow = _store_workflow(pg_engine, f"direct-unique-{uuid.uuid4().hex}")
    result = _decision(pg_engine, workflow, "approved")
    duplicate = WorkflowReviewDecision(
        id=str(uuid.uuid4()),
        workflow_id=workflow.id,
        migration_id=result.migration_id,
        decision="approved",
        artifact_checksum=result.artifact_checksum,
        report_checksum=result.report_checksum,
        evidence_fingerprint=result.evidence_fingerprint,
        reviewer_identity="phase7f-direct-insert",
        reason=None,
    )
    with Session(pg_engine) as session:
        session.add(duplicate)
        with pytest.raises(IntegrityError) as raised:
            session.commit()
        session.rollback()
    assert (
        getattr(getattr(raised.value.orig, "diag", None), "constraint_name", None)
        == "uq_review_decision_workflow"
    )
    decisions, audits = _decision_rows(pg_engine, workflow.id)
    assert len(decisions) == len(audits) == 1


def test_f_decision_and_audit_writes_are_atomic_on_audit_failure(
    pg_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = _store_workflow(pg_engine, f"audit-atomic-{uuid.uuid4().hex}")
    with Session(pg_engine) as session:
        first_event = session.scalar(
            select(AuditEvent).where(AuditEvent.workflow_id == workflow.id)
        )
    assert first_event is not None
    original_audit = workflow_store._audit

    def duplicate_audit_id(
        workflow_id: str, event_type: str, detail: dict[str, object]
    ) -> AuditEvent:
        item = original_audit(workflow_id, event_type, detail)
        item.id = first_event.id
        return item

    with monkeypatch.context() as context:
        context.setattr(workflow_store, "_audit", duplicate_audit_id)
        with pytest.raises(WorkflowStoreError):
            _decision(pg_engine, workflow, "approved")

    decisions, audits = _decision_rows(pg_engine, workflow.id)
    assert decisions == []
    assert audits == []

    recovered = _decision(pg_engine, workflow, "approved")
    assert recovered.decision == "approved"
    decisions, audits = _decision_rows(pg_engine, workflow.id)
    assert len(decisions) == len(audits) == 1


def _test_app(settings: Settings) -> Any:
    app = create_app(settings)

    @app.get("/__phase7f__/session/{identity}")
    def install_synthetic_principal(identity: str, request: Request) -> dict[str, str]:
        request.session["user"] = {
            "identity": identity,
            "roles": ["approver"],
            "groups": ["team"],
        }
        request.session["csrf_token"] = "phase7f-isolated-csrf-token"
        return {"csrf_token": "phase7f-isolated-csrf-token"}

    return app


async def _api_get_after_restart(app: Any, workflow_id: str) -> tuple[Any, Any]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://phase7f.test") as client:
        await client.get("/__phase7f__/session/phase7f-restarted-approver")
        detail = await client.get(f"/api/v1/workflows/{workflow_id}")
        audit = await client.get(f"/api/v1/workflows/{workflow_id}/audit")
    return detail, audit


def test_api_concurrent_competitor_gets_a_safe_conflict_response(
    pg_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api import workflows as workflow_api

    workflow = _store_workflow(pg_engine, f"api-race-{uuid.uuid4().hex}")
    app = _test_app(_settings())
    original = workflow_api.record_review_decision

    def use_isolated_engine(*args: Any, **kwargs: Any) -> Any:
        return original(*args, **kwargs, engine=pg_engine)

    monkeypatch.setattr(workflow_api, "record_review_decision", use_isolated_engine)

    async def submit_pair() -> tuple[httpx.Response, httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with (
            httpx.AsyncClient(transport=transport, base_url="http://phase7f.test") as approver,
            httpx.AsyncClient(transport=transport, base_url="http://phase7f.test") as rejector,
        ):
            approver_session = await approver.get(
                "/__phase7f__/session/phase7f-concurrent-approver"
            )
            rejector_session = await rejector.get(
                "/__phase7f__/session/phase7f-concurrent-rejector"
            )
            body_base = {
                "confirm": True,
                "artifact_checksum": workflow.artifact_checksum,
                "report_checksum": workflow.report_checksum,
                "evidence_fingerprint": workflow.evidence_fingerprint,
            }

            async def post(
                client: httpx.AsyncClient,
                csrf: str,
                decision: str,
                reason: str | None = None,
            ) -> httpx.Response:
                body = {**body_base, "decision": decision}
                if reason is not None:
                    body["reason"] = reason
                return await client.post(
                    f"/api/v1/workflows/{workflow.id}/review-decision",
                    json=body,
                    headers={"X-CSRF-Token": csrf},
                )

            return await asyncio.gather(
                post(approver, approver_session.json()["csrf_token"], "approved"),
                post(
                    rejector,
                    rejector_session.json()["csrf_token"],
                    "rejected",
                    "Concurrent review needs more evidence.",
                ),
            )

    with _synchronize_prechecks(pg_engine) as backend_pids:
        approval_response, rejection_response = asyncio.run(submit_pair())

    assert len(backend_pids) == 2, (
        "Concurrent API requests must use separate PostgreSQL connections."
    )
    responses = (approval_response, rejection_response)
    assert sorted(response.status_code for response in responses) == [200, 409]
    conflict = next(response for response in responses if response.status_code == 409)
    assert conflict.json()["detail"]["error"] in {
        "decision_already_recorded",
        "workflow_terminal",
    }
    assert "IntegrityError" not in conflict.text
    assert "58863" not in conflict.text
    decisions, audits = _decision_rows(pg_engine, workflow.id)
    assert len(decisions) == len(audits) == 1
    assert audits[0].event_type == f"review_{decisions[0].decision}"


def test_g_h_decisions_and_audit_survive_engine_and_application_restart(
    pg_engine: Engine,
) -> None:
    settings = _settings()
    approved_workflow = _store_workflow(pg_engine, f"restart-approved-{uuid.uuid4().hex}")
    rejected_workflow = _store_workflow(pg_engine, f"restart-rejected-{uuid.uuid4().hex}")
    approved = _decision(pg_engine, approved_workflow, "approved")
    rejected = _decision(
        pg_engine, rejected_workflow, "rejected", reason="Reviewers need more evidence."
    )

    pg_engine.dispose()
    restarted_engine = create_engine(
        _database_url(),
        pool_size=5,
        max_overflow=0,
        connect_args={"connect_timeout": 5},
    )
    try:
        for workflow, expected in ((approved_workflow, approved), (rejected_workflow, rejected)):
            loaded = get_workflow(
                settings,
                workflow.id,
                engine=restarted_engine,
                principal=_principal("phase7f-restarted-approver", ("approver",)),
            )
            assert loaded.state == expected.workflow_state
            decisions, audits = _decision_rows(restarted_engine, workflow.id)
            assert len(decisions) == len(audits) == 1
            stored = decisions[0]
            assert stored.decision == expected.decision
            assert stored.reviewer_identity == expected.reviewer_identity
            assert stored.artifact_checksum == workflow.artifact_checksum
            assert stored.report_checksum == workflow.report_checksum
            assert stored.evidence_fingerprint == workflow.evidence_fingerprint
            assert stored.created_at is not None
            assert audits[0].event_type == f"review_{expected.decision}"

        app = _test_app(settings)
        detail_response, audit_response = asyncio.run(
            _api_get_after_restart(app, rejected_workflow.id)
        )
        assert detail_response.status_code == 200
        assert detail_response.json()["state"] == "rejected"
        assert audit_response.status_code == 200
        assert any(
            event["event_type"] == "review_rejected"
            and event["detail"]["reviewer_identity"] == rejected.reviewer_identity
            and event["detail"]["reason"] == rejected.reason
            for event in audit_response.json()["events"]
        )

        with pytest.raises(WorkflowStoreError, match="terminal|already|decision"):
            _decision(restarted_engine, rejected_workflow, "approved")
        with pytest.raises(WorkflowStoreError, match="terminal|already|decision"):
            _decision(
                restarted_engine,
                rejected_workflow,
                "rejected",
                reason="A duplicate rejection.",
            )
        with pytest.raises(WorkflowStoreError, match="terminal|already|decision"):
            _decision(
                restarted_engine,
                approved_workflow,
                "rejected",
                reason="A conflicting rejection.",
            )
        decisions, audits = _decision_rows(restarted_engine, rejected_workflow.id)
        assert len(decisions) == len(audits) == 1
    finally:
        restarted_engine.dispose()


def test_i_legacy_approval_model_and_route_keep_target_specific_contract(
    pg_engine: Engine,
) -> None:
    from app.schemas.workflow import ApprovalCreateRequest

    assert "target_identity" in ApprovalCreateRequest.model_fields
    unique = {
        constraint.name: {column.name for column in constraint.columns}
        for constraint in ApprovalRecord.__table__.constraints
        if getattr(constraint, "name", None)
    }
    assert unique["uq_approval_binding"] == {
        "workflow_id",
        "artifact_checksum",
        "report_checksum",
        "target_identity",
    }

    workflow = _store_workflow(pg_engine, f"legacy-approval-{uuid.uuid4().hex}")
    app = _test_app(_settings())

    async def submit_legacy_approval() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://phase7f.test") as client:
            await client.get("/__phase7f__/session/phase7f-legacy-approver")
            return await client.post(
                f"/api/v1/workflows/{workflow.id}/approvals",
                json={"target_identity": "phase7f-synthetic-legacy-target", "confirm": True},
                headers={"X-CSRF-Token": "phase7f-isolated-csrf-token"},
            )

    response = asyncio.run(submit_legacy_approval())
    assert response.status_code == 200
    assert response.json()["decision"] == "recorded"
    with Session(pg_engine) as session:
        legacy = session.scalar(
            select(ApprovalRecord).where(ApprovalRecord.workflow_id == workflow.id)
        )
    assert legacy is not None
    assert legacy.target_identity == "phase7f-synthetic-legacy-target"
