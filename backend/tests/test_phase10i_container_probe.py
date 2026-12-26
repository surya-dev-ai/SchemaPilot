"""The private-stack persistence probe is test-only and remains authenticated."""

from app.api import phase10i
from app.core.config import Settings
from app.db.models import Base, Phase10IProbeWorkflow
from app.main import create_app
from app.services.auth import AuthenticatedPrincipal
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from starlette.requests import Request


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "auth_required": True,
        "oidc_metadata_url": "http://phase10i-oidc:9000/.well-known/openid-configuration",
        "oidc_client_id": "phase10i-private-integration",
        "oidc_client_secret": "local-test-client-secret",
        "oidc_redirect_uri": "http://phase10i-api:8000/api/v1/auth/callback",
        "auth_session_secret": "test-session-secret-long-enough-for-integration",
        "target_execution_enabled": False,
        "allow_app_migrations": False,
        "phase10i_integration_test": False,
    }
    values.update(overrides)
    return Settings(**values)


def test_integration_probe_route_is_not_registered_by_default() -> None:
    client = TestClient(create_app(_settings()))
    response = client.post(
        "/api/v1/phase10i/probe/workflows",
        json={"run_id": "not-enabled"},
    )
    assert response.status_code == 404


def test_integration_probe_route_requires_authenticated_engineer_and_csrf() -> None:
    client = TestClient(create_app(_settings(phase10i_integration_test=True)))
    response = client.post(
        "/api/v1/phase10i/probe/workflows",
        json={"run_id": "auth-required"},
    )
    assert response.status_code == 401


def test_integration_mode_refuses_execution_or_migrations() -> None:
    try:
        _settings(
            phase10i_integration_test=True,
            target_execution_enabled=True,
        )
    except ValueError as exc:
        assert "execution and migrations off" in str(exc)
    else:
        raise AssertionError("test-only integration mode must refuse target execution")

    try:
        _settings(
            phase10i_integration_test=True,
            allow_app_migrations=True,
        )
    except ValueError as exc:
        assert "execution and migrations off" in str(exc)
    else:
        raise AssertionError("test-only integration mode must refuse application migrations")


def test_authenticated_probe_persists_and_returns_after_commit(monkeypatch, tmp_path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'phase10i-probe.db'}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(phase10i, "create_app_engine", lambda _settings: engine)
    monkeypatch.setattr(
        phase10i,
        "require_engineer",
        lambda _request: AuthenticatedPrincipal(identity="engineer@test", scheme="oidc"),
    )
    app = create_app(_settings(phase10i_integration_test=True))
    request = Request({"type": "http", "app": app, "state": {}})

    result = phase10i.create_probe_workflow(
        phase10i.ProbeWorkflowCreate(run_id="phase10i-persist-test"),
        request,
    )

    assert result["run_id"] == "phase10i-persist-test"
    with Session(engine) as session:
        record = session.scalar(
            select(Phase10IProbeWorkflow).where(Phase10IProbeWorkflow.id == result["workflow_id"])
        )
    assert record is not None
    assert record.owner_identity == "engineer@test"
