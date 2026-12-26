"""Real PostgreSQL 16 backup and isolated restore integration tests.

The Docker runtime is supplied through non-secret resource identifiers only.
Credentials are resolved from a Docker secret volume by the backend.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from app.services.target_backup_provider import (
    BACKUP_ROLE,
    BackupCredentialRef,
    BackupProviderError,
    TargetBackupProvider,
    ValidatedBackupTarget,
)

SYNTHETIC_IDENTITY = "d0775f29-5d96-40ab-a43f-28a67c6ee76b"
TEST_REFERENCE = "target_phase10i_synthetic_20261108"
SOURCE_DATABASE = "schemapilot_phase10i_backup_source"
POSTGRES_IMAGE = "postgres:16-alpine@sha256:" + "a" * 64
RESTORE_ROLE = "schemapilot_phase10i_restore"


def _runtime(**overrides: object) -> Any:
    from app.services.target_backup_postgres import DockerBackupRuntime

    values = {
        "source_container": "schemapilot-phase10i-exec-source",
        "source_container_id": "1" * 64,
        "source_data_volume": "schemapilot_phase10i_exec_source_data",
        "source_secret_volume": "schemapilot_phase10i_exec_source_secret",
        "utility_container": "schemapilot-phase10i-exec-tools",
        "utility_container_id": "2" * 64,
        "backup_secret_volume": "schemapilot_phase10i_exec_backup_secret",
        "internal_network": "schemapilot-phase10i-exec-net",
        "restore_container": "schemapilot-phase10i-exec-restore",
        "restore_container_id": "3" * 64,
        "restore_data_volume": "schemapilot_phase10i_exec_restore_data",
        "restore_secret_volume": "schemapilot_phase10i_exec_restore_secret",
        "bootstrap_secret_volume": "schemapilot_phase10i_exec_bootstrap_secret",
        "source_database_name": SOURCE_DATABASE,
        "target_reference": TEST_REFERENCE,
        "source_host_port": None,
        "postgres_image_reference": POSTGRES_IMAGE,
    }
    values.update(overrides)
    return DockerBackupRuntime(**values)


def _postgres_backend() -> Any:
    required = {
        name: os.environ.get(f"SCHEMAPILOT_PHASE10I_BACKUP_{name.upper()}")
        for name in (
            "source_container",
            "source_container_id",
            "source_data_volume",
            "source_secret_volume",
            "utility_container",
            "utility_container_id",
            "backup_secret_volume",
            "internal_network",
            "restore_container",
            "restore_container_id",
            "restore_data_volume",
            "restore_secret_volume",
            "bootstrap_secret_volume",
            "postgres_image_reference",
        )
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        pytest.skip("Phase 10I isolated PostgreSQL resource identifiers are not configured.")
    from app.services.target_backup_postgres import DockerBackupRuntime, DockerPostgresBackupBackend

    runtime = DockerBackupRuntime(
        **required,
        source_database_name=SOURCE_DATABASE,
        target_reference=TEST_REFERENCE,
    )
    return DockerPostgresBackupBackend(runtime=runtime, docker_context="desktop-linux")


def test_docker_adapter_rejects_incomplete_or_overlapping_resource_identity() -> None:
    from app.services.target_backup_postgres import DockerBackupRuntime

    with pytest.raises(ValueError):
        DockerBackupRuntime(
            source_container="schemapilot-target-db",
            source_container_id="0" * 64,
            source_data_volume="schemapilot_target_data",
            source_secret_volume="schemapilot_target_secrets",
            utility_container="phase10i-tools",
            utility_container_id="1" * 64,
            backup_secret_volume="phase10i-backup-secret",
            internal_network="schemapilot-target-net",
            restore_container="phase10i-restore",
            restore_container_id="2" * 64,
            restore_data_volume="phase10i-restore-data",
            restore_secret_volume="phase10i-restore-secret",
            bootstrap_secret_volume="phase10i-bootstrap-secret",
            source_database_name=SOURCE_DATABASE,
            target_reference=TEST_REFERENCE,
            postgres_image_reference=POSTGRES_IMAGE,
        )


def test_runtime_rejects_mutable_postgres_image_reference() -> None:
    from app.services.target_backup_postgres import DockerBackupRuntime

    with pytest.raises(ValueError):
        _runtime(postgres_image_reference="postgres:16-alpine")

    assert isinstance(_runtime(), DockerBackupRuntime)


def test_restore_commands_use_only_the_restore_login(monkeypatch, tmp_path: Path) -> None:
    from app.services.target_backup_postgres import DockerPostgresBackupBackend

    backend = DockerPostgresBackupBackend(runtime=_runtime(), docker_context="desktop-linux")
    commands: list[list[str]] = []

    def fake_process(args: list[str], **_kwargs: Any) -> Any:
        commands.append(args)
        return type("Result", (), {"returncode": 0, "stdout": b""})()

    monkeypatch.setattr(backend, "_assert_restore", lambda: None)
    monkeypatch.setattr(backend, "_archive_extension_plan", lambda _path, _expected: ([], b"toc"))
    monkeypatch.setattr(backend, "_available_extensions", lambda: {})
    monkeypatch.setattr(backend, "_prepare_restore_database", lambda *_args: None)
    monkeypatch.setattr(backend, "_install_restore_extensions", lambda *_args: None)
    monkeypatch.setattr(
        backend,
        "_capture_restore",
        lambda _target, database: type(
            "Snapshot", (), {"isolated_restore_verified": True, "restore_database_name": database}
        )(),
    )
    monkeypatch.setattr(backend, "_docker_process", fake_process)
    archive = tmp_path / "archive.dump"
    archive.write_bytes(b"synthetic archive")

    backend.verify_restore(type("Target", (), {})(), None, archive)

    assert len(commands) == 3
    for command in commands:
        if "pg_restore" not in command:
            continue
        assert "-u" in command
        assert command[command.index("-u") + 1] == "70:70"
        assert any(RESTORE_ROLE in arg for arg in command)
        assert "postgres" not in command
    restore_command = commands[1]
    assert any(arg == f"--username={RESTORE_ROLE}" for arg in restore_command)
    assert "--no-owner" in restore_command
    assert "--no-acl" in restore_command
    assert any(arg.startswith("--use-list=/dev/shm/phase10i-restore-") for arg in restore_command)


def test_restore_fingerprint_and_metadata_queries_use_restore_login(monkeypatch) -> None:
    from app.services.target_backup_postgres import DockerPostgresBackupBackend

    backend = DockerPostgresBackupBackend(runtime=_runtime(), docker_context="desktop-linux")
    commands: list[list[str]] = []

    def fake_process(args: list[str], **_kwargs: Any) -> Any:
        commands.append(args)
        psql_index = args.index("psql") if "psql" in args else len(args)
        stdout = b"[]" if "-c" in args[psql_index + 1 :] else b""
        return type("Result", (), {"returncode": 0, "stdout": stdout})()

    monkeypatch.setattr(backend, "_docker_process", fake_process)
    backend._restore_schema_fingerprint("sp_restore_test")
    backend._restore_psql("sp_restore_test", "SELECT 1")
    backend._restore_data_summary("sp_restore_test")
    backend._restore_sequence_summary("sp_restore_test")
    backend._restore_extensions("sp_restore_test")

    assert len(commands) == 5
    for command in commands:
        assert command[:4] == [
            "exec",
            "-i",
            "-u",
            "70:70",
        ]
        assert any(RESTORE_ROLE in arg for arg in command)
        assert "postgres" not in command
        assert "/bin/sh" in command


def test_restore_login_failure_and_privileged_login_are_rejected(monkeypatch) -> None:
    from app.services.target_backup_postgres import DockerPostgresBackupBackend

    backend = DockerPostgresBackupBackend(runtime=_runtime(), docker_context="desktop-linux")
    monkeypatch.setattr(
        backend,
        "_docker_process",
        lambda *_args, **_kwargs: type(
            "Result",
            (),
            {
                "returncode": 1,
                "stdout": b"",
                "stderr": b"password authentication failed",
            },
        )(),
    )
    with pytest.raises(RuntimeError, match="restore login authentication failed"):
        backend._assert_restore_login()

    elevated = {
        "role_name": RESTORE_ROLE,
        "superuser": True,
        "createdb": True,
        "createrole": False,
        "replication": False,
        "bypassrls": False,
        "no_memberships": True,
        "local_scram": True,
        "local_rule_count": 1,
        "postgresql_version": "16.15",
    }
    monkeypatch.setattr(
        backend,
        "_docker_process",
        lambda *_args, **_kwargs: type(
            "Result",
            (),
            {"returncode": 0, "stdout": json.dumps(elevated).encode("utf-8")},
        )(),
    )
    with pytest.raises(RuntimeError, match="restore login"):
        backend._assert_restore_login()


def test_restore_login_accepts_only_least_privileged_scram_identity(monkeypatch) -> None:
    from app.services.target_backup_postgres import DockerPostgresBackupBackend

    backend = DockerPostgresBackupBackend(runtime=_runtime(), docker_context="desktop-linux")
    valid = {
        "role_name": RESTORE_ROLE,
        "superuser": False,
        "createdb": True,
        "createrole": False,
        "replication": False,
        "bypassrls": False,
        "inherit": False,
        "no_memberships": True,
        "postgresql_version": "16.15",
    }
    commands: list[list[str]] = []

    def fake_process(args: list[str], **_kwargs: Any) -> Any:
        commands.append(args)
        if "cat" in args:
            return type(
                "Result",
                (),
                {
                    "returncode": 0,
                    "stdout": b"local all all scram-sha-256\nlocal replication all scram-sha-256\n",
                },
            )()
        return type(
            "Result",
            (),
            {"returncode": 0, "stdout": json.dumps(valid).encode("utf-8")},
        )()

    monkeypatch.setattr(backend, "_docker_process", fake_process)
    backend._assert_restore_login()

    command = commands[0]
    assert f"--username={RESTORE_ROLE}" in command
    assert "--dbname=postgres" in command
    assert "/var/run/postgresql" in " ".join(command)
    assert "pg_hba_file_rules" not in " ".join(command)
    hba_check = commands[1]
    assert hba_check[:4] == ["exec", "-u", "70:70", backend.runtime.restore_container_id]
    assert "pg_hba.conf" in " ".join(hba_check)


def test_local_hba_parser_rejects_non_scram_and_included_rules() -> None:
    from app.services.target_backup_postgres import _has_scram_local_hba

    assert _has_scram_local_hba(
        "# comment\nlocal all all scram-sha-256\nlocal replication all scram-sha-256\n"
    )
    assert not _has_scram_local_hba("local all all trust\n")
    assert not _has_scram_local_hba("local all all scram-sha-256\ninclude extra_hba.conf\n")


def test_restore_requires_secret_and_scram_local_auth_configuration(monkeypatch) -> None:
    from app.services.target_backup_postgres import DockerPostgresBackupBackend

    backend = DockerPostgresBackupBackend(runtime=_runtime(), docker_context="desktop-linux")
    container = {
        "Id": backend.runtime.restore_container_id,
        "Name": f"/{backend.runtime.restore_container}",
        "State": {"Status": "running", "Health": {"Status": "healthy"}},
        "Config": {
            "Image": POSTGRES_IMAGE,
            "Env": [
                "POSTGRES_PASSWORD_FILE=/run/secrets/postgres_password",
                "POSTGRES_USER=postgres",
                "POSTGRES_INITDB_ARGS=--auth-local=scram-sha-256",
            ],
        },
        "Image": "sha256:" + "b" * 64,
        "HostConfig": {"NetworkMode": "none", "PortBindings": {}},
        "Mounts": [
            {
                "Type": "volume",
                "Name": backend.runtime.restore_data_volume,
                "Destination": "/var/lib/postgresql/data",
                "RW": True,
            },
            {
                "Type": "volume",
                "Name": backend.runtime.restore_secret_volume,
                "Destination": "/run/phase10i-restore-secrets",
                "RW": False,
            },
            {
                "Type": "volume",
                "Name": backend.runtime.bootstrap_secret_volume,
                "Destination": "/run/secrets",
                "RW": False,
            },
        ],
    }
    monkeypatch.setattr(backend, "_inspect_container", lambda _container_id: container)
    monkeypatch.setattr(
        backend,
        "_inspect_postgres_image",
        lambda: {
            "Id": container["Image"],
            "RepoDigests": ["postgres@sha256:" + "a" * 64],
        },
    )
    monkeypatch.setattr(backend, "_assert_tool_major_version", lambda *_args: None)
    monkeypatch.setattr(
        backend,
        "_docker_process",
        lambda *_args, **_kwargs: type("Result", (), {"returncode": 1, "stdout": b""})(),
    )
    with pytest.raises(RuntimeError, match="secret is unavailable"):
        backend._assert_restore()

    container["Config"]["Env"][-1] = "POSTGRES_INITDB_ARGS=--auth-local=trust"
    with pytest.raises(RuntimeError, match="authentication configuration"):
        backend._assert_restore()

    container["Config"]["Env"] = [
        "POSTGRES_PASSWORD_FILE=/run/secrets/postgres_password",
        "POSTGRES_USER=postgres",
        "POSTGRES_INITDB_ARGS=--auth-local=scram-sha-256",
        "POSTGRES_PASSWORD=bootstrap-value",
    ]
    with pytest.raises(RuntimeError, match="credentials must use protected files"):
        backend._assert_restore()


def test_source_and_utility_reject_floating_postgres_tags(monkeypatch) -> None:
    from app.services.target_backup_postgres import DockerPostgresBackupBackend

    backend = DockerPostgresBackupBackend(runtime=_runtime(), docker_context="desktop-linux")
    source = {
        "Config": {"Image": "postgres:16-alpine"},
        "Image": "sha256:" + "b" * 64,
    }
    utility = {
        "Config": {"Image": POSTGRES_IMAGE},
        "Image": "sha256:" + "b" * 64,
    }
    monkeypatch.setattr(
        backend,
        "_inspect_container",
        lambda container_id: (
            source if container_id == backend.runtime.source_container_id else utility
        ),
    )
    monkeypatch.setattr(backend, "_inspect_network", lambda _network: {})
    monkeypatch.setattr(
        backend,
        "_inspect_postgres_image",
        lambda: {
            "Id": "sha256:" + "b" * 64,
            "RepoDigests": ["postgres@sha256:" + "a" * 64],
        },
    )
    with pytest.raises(RuntimeError, match="source or utility image"):
        backend._assert_source_and_utility()


def test_container_image_must_match_approved_digest_and_inspected_image() -> None:
    from app.services.target_backup_postgres import _verify_postgres_image

    approved_digest = "a" * 64
    image_id = "sha256:" + "b" * 64
    container = {
        "Config": {"Image": f"postgres:16-alpine@sha256:{approved_digest}"},
        "Image": image_id,
    }
    image = {
        "Id": image_id,
        "RepoDigests": [f"postgres@sha256:{approved_digest}"],
    }
    _verify_postgres_image(container, POSTGRES_IMAGE, image)

    invalid_cases = [
        (
            {**container, "Image": "sha256:" + "c" * 64},
            image,
        ),
        (
            container,
            {"Id": image_id, "RepoDigests": ["postgres@sha256:" + "c" * 64]},
        ),
        (
            container,
            {
                "Id": image_id,
                "RepoDigests": [
                    f"postgres@sha256:{approved_digest}",
                    "postgres@sha256:" + "c" * 64,
                ],
            },
        ),
        (
            container,
            {"Id": "sha256:" + "c" * 64, "RepoDigests": [f"postgres@sha256:{approved_digest}"]},
        ),
        (container, {"Id": image_id}),
        (container, {"Id": image_id, "RepoDigests": []}),
    ]
    for candidate_container, candidate_image in invalid_cases:
        with pytest.raises(RuntimeError, match="image"):
            _verify_postgres_image(candidate_container, POSTGRES_IMAGE, candidate_image)

    with pytest.raises(RuntimeError, match="image"):
        _verify_postgres_image(
            container,
            "postgres:16-alpine",
            image,
        )


def test_archive_extension_plan_is_allowlisted_and_matches_archive_sql() -> None:
    from app.services.target_backup_postgres import _archive_extension_requirements

    toc = b"; 1; 0 0 EXTENSION - plpgsql\n; 2; 0 0 COMMENT - EXTENSION plpgsql\n"
    restore_sql = b"CREATE EXTENSION IF NOT EXISTS plpgsql WITH SCHEMA pg_catalog VERSION '1.0';\n"
    assert _archive_extension_requirements(toc, restore_sql) == [("plpgsql", "1.0")]
    assert _archive_extension_requirements(
        toc,
        b"CREATE EXTENSION IF NOT EXISTS plpgsql WITH SCHEMA pg_catalog;\n",
        expected_extensions=[{"name": "plpgsql", "version": "1.0"}],
    ) == [("plpgsql", "1.0")]

    with pytest.raises(RuntimeError, match="extension"):
        _archive_extension_requirements(
            toc,
            b"CREATE EXTENSION IF NOT EXISTS plpgsql WITH SCHEMA pg_catalog;\n",
            expected_extensions=[{"name": "plpgsql", "version": "1.1"}],
        )

    with pytest.raises(RuntimeError, match="extension"):
        _archive_extension_requirements(
            b"; 1; 0 0 EXTENSION - unknown_ext\n",
            b"CREATE EXTENSION IF NOT EXISTS unknown_ext VERSION '1.0';\n",
        )

    with pytest.raises(RuntimeError, match="extension"):
        _archive_extension_requirements(
            b"; 1; 0 0 EXTENSION - plpgsql\n",
            b"CREATE EXTENSION IF NOT EXISTS plpgsql VERSION '1.0';\n",
        )

    with pytest.raises(RuntimeError, match="extension"):
        _archive_extension_requirements(
            b"; 1; 0 0 EXTENSION - plpgsql\n",
            b"",
        )


def test_extension_preflight_rejects_missing_files_and_incompatible_versions() -> None:
    from app.services.target_backup_postgres import _validate_extension_availability

    required = [("plpgsql", "1.0")]
    _validate_extension_availability(required, {"plpgsql": {"1.0": True}})
    with pytest.raises(RuntimeError, match="extension"):
        _validate_extension_availability(required, {})
    with pytest.raises(RuntimeError, match="extension"):
        _validate_extension_availability(required, {"plpgsql": {"1.1": True}})
    with pytest.raises(RuntimeError, match="extension"):
        _validate_extension_availability(required, {"plpgsql": {"1.0": False}})


def test_extension_toc_filter_omits_bootstrapped_creation_entries() -> None:
    from app.services.target_backup_postgres import _filter_extension_toc

    toc = (
        b"; Archive created at 2026-11-10\n"
        b"; 1; 0 0 EXTENSION - plpgsql\n"
        b"; 2; 0 0 COMMENT - EXTENSION plpgsql\n"
        b"; 3; 0 0 TABLE DATA - sample\n"
    )
    filtered = _filter_extension_toc(toc, {"plpgsql"})
    assert b"EXTENSION - plpgsql" not in filtered
    assert b"COMMENT - EXTENSION plpgsql" in filtered
    assert b"TABLE DATA - sample" in filtered


def test_extension_bootstrap_uses_admin_for_database_and_restore_login_for_extension(
    monkeypatch,
) -> None:
    from app.services.target_backup_postgres import DockerPostgresBackupBackend

    backend = DockerPostgresBackupBackend(runtime=_runtime(), docker_context="desktop-linux")
    commands: list[list[str]] = []

    def fake_process(args: list[str], **_kwargs: Any) -> Any:
        commands.append(args)
        return type("Result", (), {"returncode": 0, "stdout": b""})()

    monkeypatch.setattr(backend, "_docker_process", fake_process)
    with pytest.raises(RuntimeError, match="bootstrap credentials"):
        backend._bootstrap_process(["psql"])

    backend._bootstrap_window_open = True
    backend._prepare_restore_database("sp_restore_test")
    backend._bootstrap_window_open = False
    with pytest.raises(RuntimeError, match="bootstrap credentials"):
        backend._bootstrap_process(["psql"])
    monkeypatch.setattr(
        backend,
        "_restore_process",
        lambda args, **_kwargs: (
            commands.append(args) or type("Result", (), {"returncode": 0, "stdout": b"[]"})
        )(),
    )
    backend._install_restore_extensions("sp_restore_test", [("plpgsql", "1.0")])

    commands_text = [" ".join(command) for command in commands]
    assert sum("CREATE EXTENSION plpgsql" in command for command in commands_text) == 1
    assert any(
        "createdb" in command and "--template=template0" in command for command in commands_text
    )
    admin_commands = [command for command in commands_text if "phase10i-bootstrap" in command]
    assert len(admin_commands) == 1
    assert "--username=postgres" in admin_commands[0]
    extension_command = next(command for command in commands_text if "CREATE EXTENSION" in command)
    assert f"--username={RESTORE_ROLE}" in extension_command
    assert "--username=postgres" not in extension_command


def test_extension_already_present_is_not_created_twice(monkeypatch) -> None:
    from app.services.target_backup_postgres import DockerPostgresBackupBackend

    backend = DockerPostgresBackupBackend(runtime=_runtime(), docker_context="desktop-linux")
    commands: list[list[str]] = []
    inventory = json.dumps([{"name": "plpgsql", "version": "1.0", "schema": "pg_catalog"}]).encode(
        "utf-8"
    )

    def fake_process(args: list[str], **_kwargs: Any) -> Any:
        commands.append(args)
        return type("Result", (), {"returncode": 0, "stdout": inventory})()

    monkeypatch.setattr(backend, "_docker_process", fake_process)
    backend._install_restore_extensions("sp_restore_test", [("plpgsql", "1.0")])
    assert len(commands) == 1
    assert "CREATE EXTENSION" not in " ".join(commands[0])

    inventory = json.dumps([{"name": "plpgsql", "version": "0.9", "schema": "pg_catalog"}]).encode(
        "utf-8"
    )
    with pytest.raises(RuntimeError, match="extension version"):
        backend._install_restore_extensions("sp_restore_test", [("plpgsql", "1.0")])


def test_restore_extension_preflight_happens_before_restore_and_admin_stops_after_bootstrap(
    monkeypatch, tmp_path: Path
) -> None:
    from app.services.target_backup_postgres import DockerPostgresBackupBackend

    backend = DockerPostgresBackupBackend(runtime=_runtime(), docker_context="desktop-linux")
    commands: list[list[str]] = []

    def fake_process(args: list[str], **_kwargs: Any) -> Any:
        commands.append(args)
        if "pg_available_extension_versions" in " ".join(args):
            stdout = b'{"plpgsql":{"1.0":true}}'
        else:
            stdout = b""
        return type("Result", (), {"returncode": 0, "stdout": stdout})()

    monkeypatch.setattr(backend, "_assert_restore", lambda: None)
    monkeypatch.setattr(
        backend,
        "_archive_extension_plan",
        lambda _path, _expected: ([("plpgsql", "1.0")], b"filtered toc"),
    )
    monkeypatch.setattr(backend, "_write_restore_toc", lambda *_args: None)
    monkeypatch.setattr(backend, "_install_restore_extensions", lambda *_args: None)
    monkeypatch.setattr(
        backend,
        "_capture_restore",
        lambda _target, database: type(
            "Snapshot", (), {"isolated_restore_verified": True, "restore_database_name": database}
        )(),
    )
    monkeypatch.setattr(backend, "_docker_process", fake_process)
    archive = tmp_path / "archive.dump"
    archive.write_bytes(b"synthetic archive")

    backend.verify_restore(type("Target", (), {})(), None, archive)

    bootstrap_indexes = [
        index for index, command in enumerate(commands) if "phase10i-bootstrap" in command
    ]
    restore_index = next(index for index, command in enumerate(commands) if "pg_restore" in command)
    assert bootstrap_indexes
    assert max(bootstrap_indexes) < restore_index
    assert all(
        "--username=postgres" not in " ".join(command) for command in commands[restore_index:]
    )
    restore_command = " ".join(commands[restore_index])
    assert f"--username={RESTORE_ROLE}" in restore_command
    assert "--use-list=/dev/shm/phase10i-restore-" in restore_command


def test_restore_failure_after_bootstrap_drops_partial_database_as_restore_login(
    monkeypatch, tmp_path: Path
) -> None:
    from app.services.target_backup_postgres import DockerPostgresBackupBackend

    backend = DockerPostgresBackupBackend(runtime=_runtime(), docker_context="desktop-linux")
    commands: list[list[str]] = []

    def fake_process(args: list[str], **_kwargs: Any) -> Any:
        commands.append(args)
        if "pg_available_extension_versions" in " ".join(args):
            return type("Result", (), {"returncode": 0, "stdout": b'{"plpgsql":{"1.0":true}}'})()
        if "pg_restore" in args:
            return type("Result", (), {"returncode": 1, "stdout": b""})()
        return type("Result", (), {"returncode": 0, "stdout": b""})()

    monkeypatch.setattr(backend, "_assert_restore", lambda: None)
    monkeypatch.setattr(
        backend,
        "_archive_extension_plan",
        lambda _path, _expected: ([("plpgsql", "1.0")], b"filtered toc"),
    )
    monkeypatch.setattr(backend, "_write_restore_toc", lambda *_args: None)
    monkeypatch.setattr(backend, "_install_restore_extensions", lambda *_args: None)
    monkeypatch.setattr(backend, "_docker_process", fake_process)
    archive = tmp_path / "archive.dump"
    archive.write_bytes(b"synthetic archive")

    with pytest.raises(RuntimeError, match="isolated PostgreSQL restore failed"):
        backend.verify_restore(type("Target", (), {})(), None, archive)

    cleanup = next(command for command in commands if "dropdb" in command)
    assert f"--username={RESTORE_ROLE}" in cleanup
    assert "--username=postgres" not in " ".join(cleanup)


def test_restore_bootstrap_failure_stops_before_archive_restore(
    monkeypatch, tmp_path: Path
) -> None:
    from app.services.target_backup_postgres import DockerPostgresBackupBackend

    backend = DockerPostgresBackupBackend(runtime=_runtime(), docker_context="desktop-linux")
    restore_calls: list[list[str]] = []
    monkeypatch.setattr(backend, "_assert_restore", lambda: None)
    monkeypatch.setattr(
        backend,
        "_archive_extension_plan",
        lambda _path, _expected: ([("plpgsql", "1.0")], b"filtered toc"),
    )
    monkeypatch.setattr(backend, "_available_extensions", lambda: {"plpgsql": {"1.0": True}})
    monkeypatch.setattr(
        backend,
        "_prepare_restore_database",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("bootstrap failed")),
    )
    monkeypatch.setattr(
        backend, "_restore_process", lambda args, **_kwargs: restore_calls.append(args)
    )
    archive = tmp_path / "archive.dump"
    archive.write_bytes(b"synthetic archive")

    with pytest.raises(RuntimeError, match="isolated restore bootstrap failed"):
        backend.verify_restore(type("Target", (), {})(), None, archive)
    assert restore_calls == []


def test_restore_ownership_check_rejects_non_normalized_owner_or_grants(monkeypatch) -> None:
    from app.services.target_backup_postgres import DockerPostgresBackupBackend

    backend = DockerPostgresBackupBackend(runtime=_runtime(), docker_context="desktop-linux")
    observed = {
        "database_name": "sp_restore_test",
        "restore_role": RESTORE_ROLE,
        "application_schema_count": 2,
        "unexpected_owner_count": 0,
        "unexpected_grant_count": 0,
        "unexpected_database_grant_count": 0,
    }
    commands: list[list[str]] = []

    def fake_process(args: list[str], **_kwargs: Any) -> Any:
        commands.append(args)
        return type(
            "Result", (), {"returncode": 0, "stdout": json.dumps(observed).encode("utf-8")}
        )()

    monkeypatch.setattr(backend, "_docker_process", fake_process)
    backend._assert_restore_object_ownership("sp_restore_test")
    assert f"--username={RESTORE_ROLE}" in commands[0]
    query = " ".join(commands[0])
    assert "pg_extension" in query
    assert "unexpected_grant_count" in query
    assert "unexpected_database_grant_count" in query

    observed["unexpected_owner_count"] = 1
    with pytest.raises(RuntimeError, match="ownership or privilege"):
        backend._assert_restore_object_ownership("sp_restore_test")
    observed["unexpected_owner_count"] = 0
    observed["unexpected_grant_count"] = 1
    with pytest.raises(RuntimeError, match="ownership or privilege"):
        backend._assert_restore_object_ownership("sp_restore_test")


def test_runtime_inspects_resolved_image_identity(monkeypatch) -> None:
    from app.services.target_backup_postgres import DockerPostgresBackupBackend

    backend = DockerPostgresBackupBackend(runtime=_runtime(), docker_context="desktop-linux")
    commands: list[list[str]] = []

    def fake_process(args: list[str], **_kwargs: Any) -> Any:
        commands.append(args)
        if args[:2] == ["image", "inspect"]:
            response = [
                {
                    "Id": "sha256:" + "b" * 64,
                    "RepoDigests": ["postgres@sha256:" + "a" * 64],
                }
            ]
        else:
            response = [
                {
                    "Config": {"Image": POSTGRES_IMAGE},
                    "Image": "sha256:" + "b" * 64,
                }
            ]
        return type(
            "Result",
            (),
            {"returncode": 0, "stdout": json.dumps(response).encode("utf-8")},
        )()

    monkeypatch.setattr(backend, "_docker_process", fake_process)
    container = backend._inspect_container("container-id")
    image = backend._inspect_postgres_image()
    from app.services.target_backup_postgres import _verify_postgres_image

    _verify_postgres_image(container, POSTGRES_IMAGE, image)
    assert ["image", "inspect", POSTGRES_IMAGE] in commands


def test_runtime_mount_validation_ignores_tmpfs_but_rejects_extra_volumes() -> None:
    from app.services.target_backup_postgres import _named_volume_mounts

    mounts = [
        {"Type": "volume", "Name": "phase10i_backup_secret", "RW": False},
        {"Type": "tmpfs", "Name": None, "Destination": "/var/lib/postgresql/data", "RW": True},
    ]
    assert _named_volume_mounts(mounts) == {"phase10i_backup_secret": False}
    mounts.append({"Type": "volume", "Name": "unexpected_anonymous_volume", "RW": True})
    assert _named_volume_mounts(mounts) == {
        "phase10i_backup_secret": False,
        "unexpected_anonymous_volume": True,
    }


def test_postgres_server_address_matches_docker_ip_with_interface_prefix() -> None:
    from app.services.target_backup_postgres import _same_ip_address

    assert _same_ip_address("172.27.0.2/32", "172.27.0.2")
    assert _same_ip_address("2001:db8::2/128", "2001:db8::2")
    assert not _same_ip_address("172.27.0.3/32", "172.27.0.2")


def test_schema_dump_fingerprint_normalizes_postgres_restrict_tokens() -> None:
    from app.services.target_backup_postgres import _normalize_schema_dump

    first = b"CREATE TABLE x (id integer);\n\\restrict abc123\n\\unrestrict abc123\n"
    second = b"CREATE TABLE x (id integer);\n\\restrict xyz789\n\\unrestrict xyz789\n"
    assert _normalize_schema_dump(first) == _normalize_schema_dump(second)


@pytest.mark.integration
def test_real_restore_login_uses_scram_socket_and_rejects_privileged_access() -> None:
    backend = _postgres_backend()
    backend._assert_restore()
    backend._assert_restore_login()

    identity = backend._restore_process(
        [
            "psql",
            "-X",
            "-A",
            "-t",
            "--no-password",
            f"--username={RESTORE_ROLE}",
            "--dbname=postgres",
            "-c",
            "SELECT current_user, rolsuper FROM pg_roles WHERE rolname=current_user;",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    assert identity.returncode == 0
    assert (identity.stdout or b"").decode("ascii").strip() == f"{RESTORE_ROLE}|f"

    privileged = backend._restore_process(
        [
            "psql",
            "-X",
            "-v",
            "ON_ERROR_STOP=1",
            "--no-password",
            f"--username={RESTORE_ROLE}",
            "--dbname=postgres",
            "-c",
            "SELECT pg_read_file('/dev/null');",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    assert privileged.returncode != 0

    wrong_password_probe = backend._docker_process(
        [
            "exec",
            "-u",
            "70:70",
            backend.runtime.restore_container_id,
            "/bin/sh",
            "-c",
            "set -eu; f=$(mktemp /dev/shm/phase10i-wrong-pgpass.XXXXXX); "
            "trap 'rm -f \"$f\"' EXIT; "
            "printf '*:*:*:schemapilot_phase10i_restore:DefinitelyWrongTestPassword_123456\\n' "
            '> "$f"; chmod 0600 "$f"; '
            'PGPASSFILE="$f" PGHOST=/var/run/postgresql '
            "psql -X -w -U schemapilot_phase10i_restore -d postgres -c 'SELECT 1' "
            ">/dev/null 2>&1",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    assert wrong_password_probe.returncode != 0


@pytest.mark.integration
def test_real_custom_archive_restores_into_separate_postgresql_16(tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("The protected Windows backup directory ACL is part of this integration.")
    backend = _postgres_backend()
    credential = BackupCredentialRef(
        role_name=BACKUP_ROLE,
        secret_source="target_backup_password",
    )
    probe = ValidatedBackupTarget.from_verified_target(
        target_reference=TEST_REFERENCE,
        database_name=SOURCE_DATABASE,
        expected_installation_uuid=SYNTHETIC_IDENTITY,
        postgresql_major_version=16,
        baseline_schema_fingerprint="sha256:" + "0" * 64,
        baseline_data_fingerprint="sha256:" + "0" * 64,
        verified_installation_uuid=SYNTHETIC_IDENTITY,
        verified_database_name=SOURCE_DATABASE,
        verified_postgresql_version="16.15",
        connection_descriptor=backend.runtime,
    )
    source = backend.capture_target(probe, credential)
    target = ValidatedBackupTarget.from_verified_target(
        target_reference=TEST_REFERENCE,
        database_name=SOURCE_DATABASE,
        expected_installation_uuid=SYNTHETIC_IDENTITY,
        postgresql_major_version=16,
        baseline_schema_fingerprint=source.schema_fingerprint,
        baseline_data_fingerprint=source.data_fingerprint,
        verified_installation_uuid=source.installation_uuid,
        verified_database_name=source.database_name,
        verified_postgresql_version=source.postgresql_version,
        connection_descriptor=backend.runtime,
    )
    provider = TargetBackupProvider(
        backend=backend,
        repository_root=Path(__file__).resolve().parents[2],
    )
    destination_text = os.environ.get("SCHEMAPILOT_PHASE10I_BACKUP_DESTINATION")
    if not destination_text:
        pytest.skip("The approved protected Phase 10I backup destination is not configured.")
    destination = Path(destination_text)
    if not destination.is_dir():
        pytest.skip("The already protected backup directory is unavailable.")
    final = provider.create_backup(
        target=target,
        credential=credential,
        destination=destination,
    )

    archive = final / "archive.dump"
    manifest = json.loads((final / "manifest.json").read_text(encoding="utf-8"))
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert archive.stat().st_size > 0
    assert manifest["archive"]["format"] == "postgresql-custom"
    assert manifest["archive"]["size_bytes"] == archive.stat().st_size
    assert manifest["archive"]["sha256"] == checksum
    assert (final / "archive.sha256").read_text(encoding="ascii") == (f"{checksum}  archive.dump\n")
    assert manifest["target"]["identity_reference"] == TEST_REFERENCE
    assert manifest["baseline"]["schema_fingerprint"] == source.schema_fingerprint
    assert manifest["baseline"]["data_fingerprint"] == source.data_fingerprint
    assert manifest["completion_status"] == "verified"
    assert manifest["restore_verification"] == "verified"
    serialized = json.dumps(manifest).casefold()
    assert SYNTHETIC_IDENTITY not in serialized
    assert "password" not in serialized
    assert "connection" not in serialized

    corrupt = tmp_path / "corrupt.dump"
    archive_bytes = archive.read_bytes()
    corrupt.write_bytes(archive_bytes[: max(1, len(archive_bytes) // 2)])
    assert backend.verify_archive(target, credential, corrupt) is False

    mismatch = ValidatedBackupTarget.from_verified_target(
        target_reference="target_phase10i_wrong_reference_01",
        database_name=SOURCE_DATABASE,
        expected_installation_uuid=SYNTHETIC_IDENTITY,
        postgresql_major_version=16,
        baseline_schema_fingerprint=source.schema_fingerprint,
        baseline_data_fingerprint=source.data_fingerprint,
        verified_installation_uuid=SYNTHETIC_IDENTITY,
        verified_database_name=SOURCE_DATABASE,
        verified_postgresql_version="16.15",
        connection_descriptor=backend.runtime,
    )
    with pytest.raises(BackupProviderError, match="backup_target_identity_unverified"):
        provider.create_backup(
            target=mismatch,
            credential=credential,
            destination=destination,
        )

    assert source.sequence_summary == backend.last_restore.sequence_summary
    assert source.extensions == backend.last_restore.extensions
    assert source.schema_fingerprint == backend.last_restore.schema_fingerprint
    assert source.data_fingerprint == backend.last_restore.data_fingerprint
