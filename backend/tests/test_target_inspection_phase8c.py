"""Phase 8C target configuration and read-only inspection contracts."""

from __future__ import annotations

import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.core.config import Settings
from app.main import create_app
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine.url import make_url
from sqlalchemy.exc import OperationalError


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    password = tmp_path / "inspector-password"
    identity = tmp_path / "expected-identity"
    password.write_bytes(b"x" * 64)
    identity.write_text("63f6bc20-163d-4b84-866b-799ce2194301", encoding="ascii")
    values: dict[str, object] = {
        "target_database_url": (
            "postgresql+psycopg://schemapilot_target_inspector@127.0.0.1:5436/schemapilot_target"
        ),
        "target_inspection_enabled": True,
        "target_inspector_password_file": str(password),
        "target_expected_identity_file": str(identity),
        "target_expected_database_name": "schemapilot_target",
        "target_expected_inspector_role": "schemapilot_target_inspector",
        "app_database_url": "postgresql+psycopg://app:masked@127.0.0.1:5432/schemapilot",
        "demo_database_url": "postgresql+psycopg://demo:masked@127.0.0.1:5434/schemapilot_bookstore",
        "sandbox_database_url": "postgresql+psycopg://sandbox:masked@127.0.0.1:5433/schemapilot_sandbox",
        "target_execution_enabled": False,
        "allow_app_migrations": False,
    }
    values.update(overrides)
    return Settings.model_construct(**values)


def _target_inspector():
    try:
        return importlib.import_module("app.services.target_inspector")
    except ModuleNotFoundError:
        pytest.fail("target inspection service is not implemented")


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return self

    def one(self):
        return self._rows[0]

    def all(self):
        return self._rows


class _Connection:
    def __init__(self, markers, identity=None):
        self.markers = markers
        self.identity = identity or {
            "database_name": "schemapilot_target",
            "role_name": "schemapilot_target_inspector",
            "version_num": "160015",
            "server_version": "16.15",
            "server_address": "172.20.0.2",
            "server_port": 5432,
            "read_only": "on",
        }
        self.statements = []
        self.dialect = postgresql.dialect()
        self.connection = SimpleNamespace(
            driver_connection=SimpleNamespace(info=SimpleNamespace(host="127.0.0.1", port=5436))
        )

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def exec_driver_sql(self, sql):
        self.statements.append(sql)

    def execute(self, statement, _params=None):
        sql = str(statement)
        self.statements.append(sql)
        if "AS database_name" in sql:
            return _Result([self.identity])
        if "FROM schemapilot_metadata.target_instance" in sql:
            return _Result(self.markers)
        if "FROM pg_catalog.pg_roles" in sql:
            return _Result(
                [
                    {
                        "database_connect": True,
                        "schema_usage": True,
                        "schema_create": False,
                        "database_create": False,
                        "rolsuper": False,
                        "rolcreatedb": False,
                        "rolcreaterole": False,
                        "rolbypassrls": False,
                        "owns_tables": False,
                        "select_all": True,
                        "sequence_select": True,
                        "writes_denied": True,
                        "metadata_schema_create_denied": True,
                        "identity_write_denied": True,
                    }
                ]
            )
        return _Result([])


class _Engine:
    def __init__(self, connection):
        self.connection = connection
        self.disposed = False

    def connect(self):
        return self.connection

    def dispose(self):
        self.disposed = True


def test_target_configuration_is_explicit_and_password_is_loaded_from_file(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    config = _target_inspector().validate_target_configuration(settings)
    assert config.database_name == "schemapilot_target"
    assert config.username == "schemapilot_target_inspector"
    assert config.password == "x" * 64
    assert "x" * 64 not in config.safe_url


def test_target_configuration_accepts_only_phase10i_private_dns_in_execution_mode(
    tmp_path: Path,
) -> None:
    settings = _settings(
        tmp_path,
        target_database_url=(
            "postgresql+psycopg://schemapilot_target_inspector@phase10i-target:5432/"
            "schemapilot_phase10i_target"
        ),
        target_expected_database_name="schemapilot_phase10i_target",
        target_expected_port=5432,
        target_expected_logical_name="schemapilot_phase10i_target",
        target_execution_enabled=False,
        target_inspection_private_host="phase10i-target",
        allow_app_migrations=False,
        app_database_url="postgresql+psycopg://app@phase10i-app-db:5432/schemapilot_phase10i_app",
    )
    config = _target_inspector().validate_target_configuration(settings)
    assert config.host == "phase10i-target"
    assert config.port == 5432


def test_target_configuration_rejects_unregistered_private_dns(
    tmp_path: Path,
) -> None:
    settings = _settings(
        tmp_path,
        target_database_url=(
            "postgresql+psycopg://schemapilot_target_inspector@unexpected-target:5432/"
            "schemapilot_phase10i_target"
        ),
        target_expected_database_name="schemapilot_phase10i_target",
        target_expected_port=5432,
        target_expected_logical_name="schemapilot_phase10i_target",
        target_execution_enabled=False,
        target_inspection_private_host="phase10i-target",
        app_database_url="postgresql+psycopg://app@phase10i-app-db:5432/schemapilot_phase10i_app",
    )
    with pytest.raises(_target_inspector().TargetInspectionError) as caught:
        _target_inspector().validate_target_configuration(settings)
    assert caught.value.code == "target_configuration_invalid"


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"target_inspection_enabled": False}, "target_inspection_disabled"),
        ({"target_database_url": None}, "target_not_configured"),
        (
            {"target_inspector_password_file": "Z:/missing/password"},
            "target_credentials_unavailable",
        ),
        ({"target_expected_identity_file": "Z:/missing/identity"}, "target_identity_unavailable"),
        ({"target_database_url": "not a url"}, "target_configuration_invalid"),
        (
            {
                "target_database_url": "postgresql+psycopg://user:secret@127.0.0.1:5436/schemapilot_target"
            },
            "target_configuration_invalid",
        ),
        (
            {"target_database_url": "postgresql+psycopg://other@127.0.0.1:5436/other"},
            "target_configuration_invalid",
        ),
        (
            {
                "target_database_url": "postgresql+psycopg://schemapilot_target_bootstrap@127.0.0.1:5436/schemapilot_target"
            },
            "target_configuration_invalid",
        ),
        (
            {
                "target_database_url": "postgresql+psycopg://schemapilot_target_inspector@127.0.0.1:5432/schemapilot_target"
            },
            "target_configuration_invalid",
        ),
        ({"target_database_url": "sqlite:///target.db"}, "target_configuration_invalid"),
        (
            {"app_database_url": "postgresql+psycopg://app@localhost:5436/other"},
            "target_configuration_invalid",
        ),
        (
            {"demo_database_url": "postgresql+psycopg://demo@[::1]:5436/another_db"},
            "target_configuration_invalid",
        ),
        (
            {
                "sandbox_database_url": "postgresql+psycopg://sandbox@LOCALHOST:5436/schemapilot_sandbox"
            },
            "target_configuration_invalid",
        ),
    ],
)
def test_target_configuration_fails_closed(
    tmp_path: Path, overrides: dict[str, object], code: str
) -> None:
    settings = _settings(tmp_path, **overrides)
    inspector = _target_inspector()
    with pytest.raises(inspector.TargetInspectionError) as caught:
        inspector.validate_target_configuration(settings)
    assert caught.value.code == code


def test_invalid_identity_file_is_rejected_without_echoing_value(tmp_path: Path) -> None:
    identity = tmp_path / "expected-identity"
    settings = _settings(tmp_path, target_expected_identity_file=str(identity))
    identity.write_text("not-a-uuid", encoding="ascii")
    inspector = _target_inspector()
    with pytest.raises(inspector.TargetInspectionError) as caught:
        inspector.validate_target_configuration(settings)
    assert caught.value.code == "target_identity_unavailable"
    assert "not-a-uuid" not in str(caught.value)


def test_empty_password_file_is_rejected(tmp_path: Path) -> None:
    password = tmp_path / "inspector-password"
    settings = _settings(tmp_path, target_inspector_password_file=str(password))
    password.write_bytes(b"")
    inspector = _target_inspector()
    with pytest.raises(inspector.TargetInspectionError) as caught:
        inspector.validate_target_configuration(settings)
    assert caught.value.code == "target_credentials_unavailable"


@pytest.mark.parametrize(
    "markers",
    [
        [],
        [
            {
                "installation_uuid": "63f6bc20-163d-4b84-866b-799ce2194301",
                "logical_target_name": "schemapilot_target",
            },
            {
                "installation_uuid": "63f6bc20-163d-4b84-866b-799ce2194301",
                "logical_target_name": "schemapilot_target",
            },
        ],
    ],
)
def test_missing_or_multiple_identity_markers_prevent_schema_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markers
) -> None:
    inspector = _target_inspector()
    engine = _Engine(_Connection(markers))
    monkeypatch.setattr(inspector, "create_engine", lambda *_args, **_kwargs: engine)
    with pytest.raises(inspector.TargetInspectionError) as caught:
        inspector.inspect_target(_settings(tmp_path))
    assert caught.value.code == "target_identity_mismatch"
    assert engine.disposed is True
    assert not any("n.nspname =" in sql for sql in engine.connection.statements)


@pytest.mark.parametrize(
    "identity_update",
    [
        {"database_name": "schemapilot_bookstore"},
        {"role_name": "schemapilot_target_bootstrap"},
        {"version_num": "150000", "server_version": "15.0"},
        {"read_only": "off"},
        {"server_port": 5433},
    ],
)
def test_mismatched_server_database_role_version_or_transaction_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    identity_update: dict[str, object],
) -> None:
    inspector = _target_inspector()
    marker = {
        "installation_uuid": "63f6bc20-163d-4b84-866b-799ce2194301",
        "logical_target_name": "schemapilot_target",
    }
    identity = _Connection([marker]).identity | identity_update
    engine = _Engine(_Connection([marker], identity=identity))
    monkeypatch.setattr(inspector, "create_engine", lambda *_args, **_kwargs: engine)
    with pytest.raises(inspector.TargetInspectionError) as caught:
        inspector.inspect_target(_settings(tmp_path))
    assert caught.value.code == "target_identity_mismatch"
    assert not any("n.nspname =" in sql for sql in engine.connection.statements)


@pytest.mark.parametrize(
    "marker",
    [
        {
            "installation_uuid": "00000000-0000-0000-0000-000000000000",
            "logical_target_name": "schemapilot_target",
        },
        {
            "installation_uuid": "63f6bc20-163d-4b84-866b-799ce2194301",
            "logical_target_name": "other_target",
        },
    ],
)
def test_identity_uuid_or_logical_name_mismatch_prevents_schema_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker: dict[str, str]
) -> None:
    inspector = _target_inspector()
    engine = _Engine(_Connection([marker]))
    monkeypatch.setattr(inspector, "create_engine", lambda *_args, **_kwargs: engine)
    with pytest.raises(inspector.TargetInspectionError) as caught:
        inspector.inspect_target(_settings(tmp_path))
    assert caught.value.code == "target_identity_mismatch"
    assert not any("n.nspname =" in sql for sql in engine.connection.statements)


def test_inspection_queries_are_read_only_and_target_engine_is_hardened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inspector = _target_inspector()
    marker = {
        "installation_uuid": "63f6bc20-163d-4b84-866b-799ce2194301",
        "logical_target_name": "schemapilot_target",
    }
    engine = _Engine(_Connection([marker]))
    captured = {}

    def create_engine(url, **kwargs):
        captured.update({"url": url, **kwargs})
        return engine

    monkeypatch.setattr(inspector, "create_engine", create_engine)
    response = inspector.inspect_target(_settings(tmp_path))
    assert response["verified"] is True
    assert response["inspection_read_only"] is True
    assert response["migration_execution_authorized"] is False
    assert captured["echo"] is False
    assert captured["hide_parameters"] is True
    assert "default_transaction_read_only=on" in captured["connect_args"]["options"]
    assert all(
        sql == "SET TRANSACTION READ ONLY" or sql.lstrip().upper().startswith("SELECT")
        for sql in engine.connection.statements
    )
    assert engine.disposed is True


def test_target_inspection_requires_authenticated_principal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(
        tmp_path,
        auth_required=True,
        authentication_available=True,
        auth_session_secret="test-only-session-secret-that-is-long-enough",
        auth_cookie_secure=False,
    )
    client = TestClient(create_app(settings))
    response = client.get("/api/v1/target/inspection")
    assert response.status_code == 401
    assert response.json()["detail"]["error"] == "authentication_required"


def test_target_inspection_rejects_insufficient_role(tmp_path: Path) -> None:
    settings = _settings(
        tmp_path,
        auth_required=True,
        authentication_available=True,
        auth_session_secret="test-only-session-secret-that-is-long-enough",
        auth_cookie_secure=False,
        auth_admin_roles="admin",
        auth_viewer_roles="viewer",
    )
    app = create_app(settings)

    @app.get("/__test__/session/{role}")
    def create_test_session(role: str, request: Request):
        request.session["user"] = {"identity": "synthetic-subject", "roles": [role]}
        return {"ok": True}

    client = TestClient(app)
    client.get("/__test__/session/engineer")
    response = client.get("/api/v1/target/inspection")
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "permission_denied"


def test_target_inspection_endpoint_does_not_accept_client_database_configuration(
    tmp_path: Path,
) -> None:
    client = TestClient(create_app(_settings(tmp_path)))
    response = client.get("/api/v1/target/inspection?database_url=sqlite:///attacker.db")
    assert response.status_code != 200


def test_admin_role_is_allowed_by_central_role_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(
        tmp_path,
        auth_required=True,
        authentication_available=True,
        auth_session_secret="test-only-session-secret-that-is-long-enough",
        auth_cookie_secure=False,
    )
    monkeypatch.setattr("app.api.target.inspect_target", lambda _settings: {"verified": True})
    app = create_app(settings)

    @app.get("/__test__/session/admin")
    def create_admin_session(request: Request):
        request.session["user"] = {"identity": "synthetic-admin", "roles": ["admin"]}
        return {"ok": True}

    client = TestClient(app)
    client.get("/__test__/session/admin")
    response = client.get("/api/v1/target/inspection")
    assert response.status_code == 200
    assert response.json() == {"verified": True}
    monkeypatch.setattr(
        "app.api.target.inspect_target",
        lambda _settings: (_ for _ in ()).throw(
            _target_inspector().TargetInspectionError("target_unavailable")
        ),
    )
    failed = client.get("/api/v1/target/inspection")
    assert failed.status_code == 503
    assert failed.json() == {"detail": {"error": "target_unavailable"}}


def test_target_url_contract_has_no_embedded_password(tmp_path: Path) -> None:
    url = make_url(_settings(tmp_path).target_database_url)
    assert url.password is None


def test_url_encoding_is_parsed_canonically(tmp_path: Path) -> None:
    settings = _settings(
        tmp_path,
        target_database_url=(
            "postgresql+psycopg://schemapilot_target_inspector@127.0.0.1:5436/schemapilot%5Ftarget"
        ),
    )
    assert _target_inspector().validate_target_configuration(settings).database_name == (
        "schemapilot_target"
    )


@pytest.mark.parametrize(
    ("sqlstate", "expected_code"),
    [("28P01", "target_credentials_rejected"), (None, "target_unavailable")],
)
def test_connection_failures_are_mapped_to_safe_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sqlstate: str | None,
    expected_code: str,
) -> None:
    inspector = _target_inspector()
    original_error = RuntimeError("sensitive connection detail")
    original_error.sqlstate = sqlstate

    class FailingEngine:
        disposed = False

        def connect(self):
            raise OperationalError("ignored statement", None, original_error)

        def dispose(self):
            self.disposed = True

    engine = FailingEngine()
    monkeypatch.setattr(inspector, "create_engine", lambda *_args, **_kwargs: engine)
    with pytest.raises(inspector.TargetInspectionError) as caught:
        inspector.inspect_target(_settings(tmp_path))
    assert caught.value.code == expected_code
    assert "sensitive connection detail" not in str(caught.value)
    assert engine.disposed is True
