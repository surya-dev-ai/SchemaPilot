"""Fail-closed, identity-verified read-only inspection of the dedicated target."""

from __future__ import annotations

import hmac
import ipaddress
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import Settings
from app.services.schema_inspector import assemble_snapshot, load_catalog

class TargetInspector:
    """Compatibility wrapper used by reconciliation.

    The original code expected a ``TargetInspector`` class with an ``inspect_target``
    method returning an object that provides a ``schema_fingerprint`` attribute.
    The modern implementation provides a top‑level ``inspect_target`` function that
    returns a dictionary containing the snapshot under the ``"snapshot"`` key.
    This wrapper adapts the new implementation to the legacy interface.
    """

    def __init__(self, target_reference: str):
        # ``target_reference`` is retained for API compatibility but not used
        # because validation is performed via settings.
        self.target_reference = target_reference
        self._settings = Settings()

    def inspect_target(self):
        # Call the module‑level ``inspect_target`` function and return the snapshot
        # object, which implements ``schema_fingerprint`` among other attributes.
        result = inspect_target(self._settings)
        return result["snapshot"]

TARGET_NAME = "schemapilot_target"
INSPECTOR_ROLE = "schemapilot_target_inspector"
TARGET_PORT = 5436
PHASE10I_PRIVATE_TARGET_HOST = "phase10i-target"
PHASE10I_PRIVATE_APP_HOST = "phase10i-app-db"
_PASSWORD_PATTERN = re.compile(r"^[A-Za-z0-9_+=/-]+$")


class TargetInspectionError(Exception):
    """Safe error intended for conversion to an API error code."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class TargetConfiguration:
    url: URL
    safe_url: str
    username: str
    password: str = field(repr=False)
    expected_identity: str = field(repr=False)
    database_name: str
    host: str
    port: int


def validate_target_configuration(settings: Settings) -> TargetConfiguration:
    if not getattr(settings, "target_inspection_enabled", False):
        raise TargetInspectionError("target_inspection_disabled")
    raw_url = (settings.target_database_url or "").strip()
    if not raw_url:
        raise TargetInspectionError("target_not_configured")
    try:
        url = make_url(raw_url)
        private_target = (
            getattr(settings, "target_inspection_private_host", None)
            == PHASE10I_PRIVATE_TARGET_HOST
            and url.host == PHASE10I_PRIVATE_TARGET_HOST
            and url.port == 5432
            and (url.database or "").casefold().startswith("schemapilot_phase10i")
        )
        if (
            url.drivername != "postgresql+psycopg"
            or url.password is not None
            or url.username != getattr(settings, "target_expected_inspector_role", INSPECTOR_ROLE)
            or url.database != getattr(settings, "target_expected_database_name", TARGET_NAME)
            or url.host is None
            or not (
                url.port == getattr(settings, "target_expected_port", TARGET_PORT)
                and url.host.casefold() in {"127.0.0.1", "localhost", "::1"}
                or private_target
            )
            or bool(url.query)
        ):
            raise ValueError
    except Exception:
        raise TargetInspectionError("target_configuration_invalid") from None

    for protected_name in ("app_database_url", "demo_database_url", "sandbox_database_url"):
        protected_raw = (getattr(settings, protected_name, None) or "").strip()
        if not protected_raw:
            continue
        try:
            protected = make_url(protected_raw)
        except Exception:
            raise TargetInspectionError("target_configuration_invalid") from None
        target_host = _canonical_host(url.host)
        protected_host = _canonical_host(protected.host or "")
        if (protected.port or 5432) == (url.port or 5432):
            if target_host == protected_host:
                raise TargetInspectionError("target_configuration_invalid")
            target_is_approved_private = url.host.casefold() == PHASE10I_PRIVATE_TARGET_HOST
            protected_is_approved_private = (
                protected.host or ""
            ).casefold() == PHASE10I_PRIVATE_APP_HOST
            if not (target_is_approved_private and protected_is_approved_private) and (
                _ip_literal(url.host) is None or _ip_literal(protected.host or "") is None
            ):
                raise TargetInspectionError("target_configuration_invalid")

    password = _read_file(
        getattr(settings, "target_inspector_password_file", None), "target_credentials_unavailable"
    )
    identity = _read_file(
        getattr(settings, "target_expected_identity_file", None), "target_identity_unavailable"
    )
    if not _PASSWORD_PATTERN.fullmatch(password) or len(password) < 32:
        raise TargetInspectionError("target_credentials_unavailable")
    try:
        parsed_identity = uuid.UUID(identity)
        if str(parsed_identity) != identity.lower():
            raise ValueError
    except (ValueError, AttributeError):
        raise TargetInspectionError("target_identity_unavailable") from None
    safe_url = url.render_as_string(hide_password=True)
    return TargetConfiguration(
        url=url,
        safe_url=safe_url,
        username=url.username or "",
        password=password,
        expected_identity=str(parsed_identity),
        database_name=url.database or "",
        host=url.host,
        port=url.port or 5432,
    )


def inspect_target(settings: Settings) -> dict[str, Any]:
    config = validate_target_configuration(settings)
    connect_url = config.url.set(password=config.password)
    engine = create_engine(
        connect_url,
        echo=False,
        hide_parameters=True,
        pool_pre_ping=True,
        pool_size=1,
        max_overflow=0,
        pool_timeout=5,
        connect_args={
            "connect_timeout": 5,
            "options": "-c default_transaction_read_only=on",
        },
    )
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            identity = (
                connection.execute(
                    text(
                        "SELECT current_database() AS database_name, current_user AS role_name, "
                        "current_setting('server_version_num') AS version_num, "
                        "current_setting('server_version') AS server_version, "
                        "inet_server_addr()::text AS server_address, "
                        "inet_server_port() AS server_port, "
                        "current_setting('transaction_read_only') AS read_only"
                    )
                )
                .mappings()
                .one()
            )
            driver_info = connection.connection.driver_connection.info
            actual_host = str(getattr(driver_info, "host", "")).casefold()
            actual_port = int(getattr(driver_info, "port", 0) or 0)
            if (
                identity["database_name"] != config.database_name
                or identity["role_name"] != config.username
                or int(identity["version_num"]) // 10000 != 16
                or str(identity["read_only"]).lower() != "on"
                or _canonical_host(actual_host) != _canonical_host(config.host)
                or actual_port != config.port
                or not identity["server_address"]
                or int(identity["server_port"]) != 5432
            ):
                raise TargetInspectionError("target_identity_mismatch")

            try:
                markers = (
                    connection.execute(
                        text(
                            "SELECT installation_uuid::text AS installation_uuid, "
                            "logical_target_name "
                            "FROM schemapilot_metadata.target_instance"
                        )
                    )
                    .mappings()
                    .all()
                )
            except SQLAlchemyError as exc:
                if getattr(getattr(exc, "orig", None), "sqlstate", None) == "42P01":
                    raise TargetInspectionError("target_identity_missing") from None
                raise
            if (
                len(markers) != 1
                or markers[0]["logical_target_name"]
                != getattr(settings, "target_expected_logical_name", TARGET_NAME)
                or not hmac.compare_digest(
                    str(markers[0]["installation_uuid"]).lower(), config.expected_identity
                )
            ):
                raise TargetInspectionError("target_identity_mismatch")

            privileges = (
                connection.execute(
                    text("""
                        SELECT has_database_privilege(current_user, current_database(), 'CONNECT')
                            AS database_connect,
                            has_schema_privilege(current_user, 'bookstore', 'USAGE')
                                AS schema_usage,
                            has_schema_privilege(current_user, 'bookstore', 'CREATE')
                                AS schema_create,
                            has_database_privilege(current_user, current_database(), 'CREATE')
                                AS database_create,
                            r.rolsuper, r.rolcreatedb, r.rolcreaterole, r.rolbypassrls,
                            EXISTS (
                                SELECT 1 FROM pg_catalog.pg_class c
                                JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                                WHERE n.nspname='bookstore' AND c.relkind IN ('r','p')
                                  AND c.relowner=r.oid
                            ) AS owns_tables,
                            NOT EXISTS (
                                SELECT 1 FROM pg_catalog.pg_class c
                                JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                                WHERE n.nspname='bookstore' AND c.relkind IN ('r','p')
                                  AND NOT has_table_privilege(current_user,c.oid,'SELECT')
                            ) AS select_all,
                            NOT EXISTS (
                                SELECT 1 FROM pg_catalog.pg_class s
                                JOIN pg_catalog.pg_namespace n ON n.oid=s.relnamespace
                                WHERE n.nspname='bookstore' AND s.relkind='S'
                                  AND NOT has_sequence_privilege(current_user,s.oid,'SELECT')
                            ) AS sequence_select,
                            NOT EXISTS (
                                SELECT 1 FROM pg_catalog.pg_class c
                                JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                                WHERE n.nspname='bookstore' AND c.relkind IN ('r','p')
                                  AND (has_table_privilege(current_user,c.oid,'INSERT') OR
                                       has_table_privilege(current_user,c.oid,'UPDATE') OR
                                       has_table_privilege(current_user,c.oid,'DELETE') OR
                                       has_table_privilege(current_user,c.oid,'TRUNCATE'))
                            ) AS writes_denied,
                            NOT has_schema_privilege(
                                current_user,'schemapilot_metadata','CREATE'
                            ) AS metadata_schema_create_denied,
                            NOT (
                                has_table_privilege(
                                    current_user,'schemapilot_metadata.target_instance','INSERT'
                                ) OR has_table_privilege(
                                    current_user,'schemapilot_metadata.target_instance','UPDATE'
                                ) OR has_table_privilege(
                                    current_user,'schemapilot_metadata.target_instance','DELETE'
                                ) OR has_table_privilege(
                                    current_user,'schemapilot_metadata.target_instance','TRUNCATE'
                                )
                            ) AS identity_write_denied
                        FROM pg_catalog.pg_roles r WHERE r.rolname=current_user
                    """)
                )
                .mappings()
                .one()
            )
            privilege_result = {
                "database_connect": bool(privileges["database_connect"]),
                "schema_usage": bool(privileges["schema_usage"]),
                "select_all": bool(privileges["select_all"]),
                "sequence_select": bool(privileges["sequence_select"]),
                "writes_denied": bool(privileges["writes_denied"]),
                "metadata_schema_create_denied": bool(privileges["metadata_schema_create_denied"]),
                "identity_write_denied": bool(privileges["identity_write_denied"]),
                "schema_create_denied": not bool(privileges["schema_create"]),
                "database_create_denied": not bool(privileges["database_create"]),
                "superuser": bool(privileges["rolsuper"]),
                "createdb": bool(privileges["rolcreatedb"]),
                "createrole": bool(privileges["rolcreaterole"]),
                "bypassrls": bool(privileges["rolbypassrls"]),
                "owns_tables": bool(privileges["owns_tables"]),
            }
            if not (
                privilege_result["database_connect"]
                and privilege_result["schema_usage"]
                and privilege_result["select_all"]
                and privilege_result["sequence_select"]
                and privilege_result["writes_denied"]
                and privilege_result["metadata_schema_create_denied"]
                and privilege_result["identity_write_denied"]
                and privilege_result["schema_create_denied"]
                and privilege_result["database_create_denied"]
                and not privilege_result["superuser"]
                and not privilege_result["createdb"]
                and not privilege_result["createrole"]
                and not privilege_result["bypassrls"]
                and not privilege_result["owns_tables"]
            ):
                raise TargetInspectionError("target_privileges_rejected")

            catalog = load_catalog(connection)
            snapshot = assemble_snapshot(
                catalog,
                source_id=getattr(settings, "target_expected_logical_name", TARGET_NAME),
                database_name=config.database_name,
            )
            row_counts: dict[str, int] = {}
            preparer = connection.dialect.identifier_preparer
            for table in snapshot.tables:
                qualified = (
                    f"{preparer.quote_schema(table.schema_name)}.{preparer.quote(table.name)}"
                )
                row_counts[table.name] = int(
                    connection.execute(text(f"SELECT count(*) FROM {qualified}")).scalar_one()
                )
            return {
                "logical_target_name": getattr(
                    settings, "target_expected_logical_name", TARGET_NAME
                ),
                "verified": True,
                "inspection_read_only": True,
                "migration_execution_authorized": False,
                "database_name": config.database_name,
                "postgresql_version": str(identity["server_version"]),
                "inspector_role": config.username,
                "schema": snapshot,
                "row_counts": row_counts,
                "privileges": privilege_result,
            }
    except TargetInspectionError:
        raise
    except SQLAlchemyError as exc:
        if getattr(getattr(exc, "orig", None), "sqlstate", None) == "28P01":
            raise TargetInspectionError("target_credentials_rejected") from None
        raise TargetInspectionError("target_unavailable") from None
    finally:
        engine.dispose()


def _read_file(path_value: str | None, error_code: str) -> str:
    if not path_value:
        raise TargetInspectionError(error_code)
    try:
        raw = Path(path_value).read_bytes()
        if not raw or b"\n" in raw or b"\r" in raw or raw.startswith(b"\xef\xbb\xbf"):
            raise ValueError
        return raw.decode("ascii")
    except (OSError, UnicodeError, ValueError):
        raise TargetInspectionError(error_code) from None


def _canonical_host(host: str) -> str:
    value = host.casefold().strip("[]")
    if value == "localhost":
        return "loopback"
    if value in {"127.0.0.1", "::1"}:
        return "loopback"
    return value.rstrip(".")


def _ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None
