"""Phase 9B target backup service contracts."""

from __future__ import annotations

import hashlib
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


class _MissingBackupService:
    class TargetBackupError(AssertionError):
        pass

    def __getattr__(self, name: str) -> object:
        def missing(*_args: object, **_kwargs: object) -> object:
            raise self.TargetBackupError(f"target backup service is missing {name}")

        return missing


try:
    target_backup = importlib.import_module("app.services.target_backup")
except ModuleNotFoundError as exc:
    if exc.name != "app.services.target_backup":
        raise
    target_backup = _MissingBackupService()


def _config(tmp_path: Path, **overrides: object) -> target_backup.BackupConfiguration:
    (tmp_path / "repo").mkdir(exist_ok=True)
    values: dict[str, object] = {
        "enabled": True,
        "backup_directory": tmp_path / "protected-backups",
        "repository_root": tmp_path / "repo",
        "database_name": "schemapilot_target",
        "database_host": "127.0.0.1",
        "database_port": 5436,
        "database_user": "schemapilot_target_backup",
        "archive_format": "custom",
        "acl_verified": True,
    }
    values.update(overrides)
    return target_backup.BackupConfiguration(**values)


def test_backup_requires_explicit_enablement(tmp_path: Path) -> None:
    with pytest.raises(target_backup.TargetBackupError, match="backup_disabled"):
        target_backup.validate_backup_configuration(_config(tmp_path, enabled=False))


def test_backup_destination_must_be_outside_repository(tmp_path: Path) -> None:
    repository = tmp_path / "repo"
    repository.mkdir()
    with pytest.raises(target_backup.TargetBackupError, match="backup_directory_invalid"):
        target_backup.validate_backup_configuration(
            _config(tmp_path, backup_directory=repository / "backups", repository_root=repository)
        )


def test_backup_requires_verified_directory_acl(tmp_path: Path) -> None:
    with pytest.raises(target_backup.TargetBackupError, match="backup_acl_unverified"):
        target_backup.validate_backup_configuration(_config(tmp_path, acl_verified=False))


@pytest.mark.parametrize(
    ("override", "error"),
    [
        ({"database_name": "schemapilot_bookstore"}, "backup_target_invalid"),
        ({"database_user": "schemapilot_target_bootstrap"}, "backup_role_invalid"),
        ({"database_port": 5432}, "backup_target_invalid"),
        ({"database_host": "localhost"}, "backup_target_invalid"),
    ],
)
def test_backup_target_and_role_are_pinned(
    tmp_path: Path, override: dict[str, object], error: str
) -> None:
    with pytest.raises(target_backup.TargetBackupError, match=error):
        target_backup.validate_backup_configuration(_config(tmp_path, **override))


def test_backup_command_uses_custom_archive_and_never_contains_password() -> None:
    sentinel_password = "not-a-real-secret-value"
    command = target_backup.build_pg_dump_command(
        database_name="schemapilot_target",
        host="127.0.0.1",
        port=5432,
        username="schemapilot_target_backup",
    )
    assert "--format=custom" in command
    assert "--no-owner" in command
    assert "--no-acl" in command
    assert "--dbname=schemapilot_target" in command
    assert "--username=schemapilot_target_backup" in command
    assert all(sentinel_password not in argument for argument in command)
    assert "--no-password" in command


def test_archive_is_streamed_and_nonzero_exit_is_not_finalized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "archive.dump"
    calls: list[tuple[list[str], Path]] = []

    def fake_stream(command: list[str], output: Path) -> int:
        calls.append((command, output))
        output.write_bytes(b"custom-archive")
        return 17

    monkeypatch.setattr(target_backup, "_stream_command_to_file", fake_stream)
    with pytest.raises(target_backup.TargetBackupError, match="backup_dump_failed"):
        target_backup.create_archive(
            destination,
            ["docker", "exec", "target", "pg_dump"],
            stream_command=fake_stream,
        )
    assert calls and destination.read_bytes() == b"custom-archive"
    assert not (tmp_path / "manifest.json").exists()


def test_empty_archive_and_failed_archive_listing_are_rejected(tmp_path: Path) -> None:
    destination = tmp_path / "archive.dump"
    destination.write_bytes(b"")
    with pytest.raises(target_backup.TargetBackupError, match="backup_archive_empty"):
        target_backup.verify_archive(destination, list_command=lambda _path: True)
    destination.write_bytes(b"archive")
    with pytest.raises(target_backup.TargetBackupError, match="backup_archive_invalid"):
        target_backup.verify_archive(destination, list_command=lambda _path: False)


def test_manifest_checksum_and_archive_metadata_are_consistent(tmp_path: Path) -> None:
    archive = tmp_path / "archive.dump"
    archive.write_bytes(b"verified-test-archive")
    expected_checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest = target_backup.build_manifest(
        backup_id="backup-test",
        created_at="2026-11-05T00:00:00Z",
        archive_path=archive,
        archive_checksum=expected_checksum,
        target_metadata={
            "logical_target_name": "schemapilot_target",
            "database_name": "schemapilot_target",
            "postgresql_version": "16.15",
            "schema_fingerprint": "schema-fingerprint",
            "row_counts": {"users": 10},
            "sequence_summary": {"count": 1},
            "extensions": ["plpgsql"],
            "identity_verified": True,
        },
    )
    serialized = json.dumps(manifest)
    assert manifest["archive"]["sha256"] == expected_checksum
    assert manifest["archive"]["size_bytes"] == archive.stat().st_size
    assert manifest["completion_status"] == "verified"
    for forbidden in ("password", "uuid", "database_url", "secret"):
        assert forbidden not in serialized.casefold()


def test_finalization_is_atomic_and_only_after_verification(tmp_path: Path) -> None:
    staging = tmp_path / "backup-id.partial"
    staging.mkdir()
    (staging / "archive.dump").write_bytes(b"archive")
    digest = target_backup.sha256_file(staging / "archive.dump")
    (staging / "archive.sha256").write_text(
        f"{digest}  archive.dump\n", encoding="ascii"
    )
    manifest = {"backup_id": "backup-id", "completion_status": "verified"}
    manifest["archive"] = {"sha256": digest}
    final = target_backup.finalize_backup(staging, manifest)
    assert final == tmp_path / "backup-id"
    assert (final / "manifest.json").is_file()
    assert not staging.exists()


def test_failed_operation_remains_partial_and_manifest_redacts_secrets(tmp_path: Path) -> None:
    staging = tmp_path / "backup-id.partial"
    staging.mkdir()
    with pytest.raises(target_backup.TargetBackupError, match="backup_not_verified"):
        target_backup.finalize_backup(staging, {"completion_status": "failed"})
    safe = target_backup.sanitize_backup_metadata(
        {
            "password": "never-show",
            "identity_uuid": "never-show-uuid",
            "database_url": "postgresql://user:secret@host/db",
            "schema_fingerprint": "safe-fingerprint",
        }
    )
    serialized = json.dumps(safe)
    assert "never-show" not in serialized
    assert "postgresql://" not in serialized
    assert safe["schema_fingerprint"] == "safe-fingerprint"


def test_backup_role_policy_is_read_only() -> None:
    policy = target_backup.BACKUP_ROLE_POLICY
    assert policy["login"] is True
    assert policy["connect"] is True
    assert policy["schema_usage"] == ["bookstore", "schemapilot_metadata"]
    assert policy["table_select"] is True
    assert policy["sequence_select"] is True
    assert policy["superuser"] is False
    assert policy["createdb"] is False
    assert policy["createrole"] is False
    assert policy["table_write"] is False
    assert policy["owns_objects"] is False


def test_backup_cli_requires_confirmation() -> None:
    with pytest.raises(SystemExit) as exc:
        target_backup.main([])
    assert exc.value.code == 2


def test_backup_cli_requires_ephemeral_explicit_enablement(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("SCHEMAPILOT_TARGET_BACKUP_ENABLED", raising=False)
    assert target_backup.main(["--confirm-target-backup"]) == 2
    assert capsys.readouterr().err.strip() == "backup_disabled"


def test_backup_configuration_uses_only_explicit_target_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SCHEMAPILOT_TARGET_BACKUP_ENABLED", "true")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    (tmp_path / "SchemaPilot").mkdir()
    settings = SimpleNamespace(
        target_inspection_enabled=True,
        target_execution_enabled=False,
        allow_app_migrations=False,
        target_database_url=(
            "postgresql+psycopg://schemapilot_target_inspector@127.0.0.1:5436/"
            "schemapilot_target"
        ),
        app_database_url="postgresql+psycopg://app@127.0.0.1:5432/schemapilot",
        demo_database_url="postgresql+psycopg://demo@127.0.0.1:5434/schemapilot_bookstore",
        sandbox_database_url="postgresql+psycopg://sandbox@127.0.0.1:5433/schemapilot_sandbox",
    )
    monkeypatch.setattr(target_backup, "get_settings", lambda: settings)
    config = target_backup._backup_configuration_from_environment(tmp_path / "repo")
    assert config.database_name == "schemapilot_target"
    assert config.database_host == "127.0.0.1"
    assert config.database_port == 5436
    assert config.backup_directory == tmp_path / "SchemaPilot" / "backups"


def test_backup_rejects_endpoint_alias_to_protected_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SCHEMAPILOT_TARGET_BACKUP_ENABLED", "true")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    (tmp_path / "SchemaPilot").mkdir()
    settings = SimpleNamespace(
        target_inspection_enabled=True,
        target_execution_enabled=False,
        allow_app_migrations=False,
        target_database_url=(
            "postgresql+psycopg://schemapilot_target_inspector@127.0.0.1:5436/"
            "schemapilot_target"
        ),
        app_database_url="postgresql+psycopg://app@localhost:5436/schemapilot",
        demo_database_url=None,
        sandbox_database_url=None,
    )
    monkeypatch.setattr(target_backup, "get_settings", lambda: settings)
    with pytest.raises(target_backup.TargetBackupError, match="backup_target_invalid"):
        target_backup._backup_configuration_from_environment(tmp_path / "repo")


OWNER_SID = "S-1-5-21-3075835803-2868085356-949822017-1001"
CODEX_SID = "S-1-5-21-3075835803-2868085356-949822017-1003"
SYSTEM_SID = "S-1-5-18"
ADMINISTRATORS_SID = "S-1-5-32-544"
CODEX_SANDBOX_USERS_SID = "S-1-5-21-3075835803-2868085356-949822017-1002"
UNRESOLVED_SID = "S-1-5-21-1784466046-925956574-2738855399-3027629323"
FULL_CONTROL = 2_032_127
MODIFY = 197_055
SYNCHRONIZE = 1_048_576
INHERIT_BOTH = 3


def _approved_acl_snapshot(**overrides: object) -> dict[str, object]:
    rules = [
        {
            "sid": OWNER_SID,
            "rights": FULL_CONTROL,
            "allow": True,
            "inherited": False,
            "inheritance": INHERIT_BOTH,
            "propagation": 0,
        },
        {
            "sid": CODEX_SID,
            "rights": MODIFY | SYNCHRONIZE,
            "allow": True,
            "inherited": False,
            "inheritance": INHERIT_BOTH,
            "propagation": 0,
        },
        {
            "sid": SYSTEM_SID,
            "rights": FULL_CONTROL,
            "allow": True,
            "inherited": False,
            "inheritance": INHERIT_BOTH,
            "propagation": 0,
        },
        {
            "sid": ADMINISTRATORS_SID,
            "rights": FULL_CONTROL,
            "allow": True,
            "inherited": False,
            "inheritance": INHERIT_BOTH,
            "propagation": 0,
        },
    ]
    snapshot: dict[str, object] = {
        "owner_sid": OWNER_SID,
        "dacl_protected": True,
        "current_sid": CODEX_SID,
        "rules": rules,
    }
    snapshot.update(overrides)
    return snapshot


def test_exact_four_principal_acl_is_accepted() -> None:
    assert target_backup.validate_backup_acl_snapshot(_approved_acl_snapshot()) is True


@pytest.mark.parametrize("sid", [OWNER_SID, SYSTEM_SID, ADMINISTRATORS_SID])
def test_acl_requires_full_control_for_owner_system_and_administrators(sid: str) -> None:
    snapshot = _approved_acl_snapshot()
    rules = snapshot["rules"]
    assert isinstance(rules, list)
    next(rule for rule in rules if rule["sid"] == sid)["rights"] = MODIFY
    assert target_backup.validate_backup_acl_snapshot(snapshot) is False


def test_acl_accepts_codex_modify_with_synchronize() -> None:
    assert target_backup.validate_backup_acl_snapshot(_approved_acl_snapshot()) is True


@pytest.mark.parametrize(
    "extra_rule",
    [
        {"sid": CODEX_SANDBOX_USERS_SID, "rights": MODIFY},
        {"sid": UNRESOLVED_SID, "rights": MODIFY},
        {"sid": "S-1-1-0", "rights": MODIFY},
        {"sid": "S-1-5-11", "rights": MODIFY},
        {"sid": "S-1-5-99", "rights": MODIFY},
    ],
)
def test_acl_rejects_unapproved_principals(extra_rule: dict[str, object]) -> None:
    snapshot = _approved_acl_snapshot()
    snapshot["rules"] = [*snapshot["rules"], extra_rule]  # type: ignore[misc]
    assert target_backup.validate_backup_acl_snapshot(snapshot) is False


def test_acl_rejects_missing_principal() -> None:
    snapshot = _approved_acl_snapshot()
    snapshot["rules"] = [rule for rule in snapshot["rules"] if rule["sid"] != SYSTEM_SID]  # type: ignore[index]
    assert target_backup.validate_backup_acl_snapshot(snapshot) is False


def test_acl_rejects_inherited_ace() -> None:
    snapshot = _approved_acl_snapshot()
    snapshot["rules"][1]["inherited"] = True  # type: ignore[index]
    assert target_backup.validate_backup_acl_snapshot(snapshot) is False


def test_acl_rejects_unprotected_dacl() -> None:
    assert target_backup.validate_backup_acl_snapshot(
        _approved_acl_snapshot(dacl_protected=False)
    ) is False


def test_acl_rejects_incorrect_owner() -> None:
    assert target_backup.validate_backup_acl_snapshot(
        _approved_acl_snapshot(owner_sid=SYSTEM_SID)
    ) is False


def test_modify_only_codex_identity_is_not_required_to_have_full_control() -> None:
    assert target_backup.validate_backup_acl_snapshot(
        _approved_acl_snapshot(current_sid=CODEX_SID)
    ) is True


def test_backup_directory_owner_identity_is_accepted_with_full_control() -> None:
    assert target_backup.validate_backup_acl_snapshot(
        _approved_acl_snapshot(current_sid=OWNER_SID)
    ) is True


def test_codex_identity_is_accepted_with_modify_and_synchronize() -> None:
    assert target_backup.validate_backup_acl_snapshot(
        _approved_acl_snapshot(current_sid=CODEX_SID)
    ) is True


@pytest.mark.parametrize("current_sid", ["S-1-5-21-999-888-777-1000", ""])
def test_unapproved_execution_identity_is_rejected(current_sid: str) -> None:
    assert target_backup.validate_backup_acl_snapshot(
        _approved_acl_snapshot(current_sid=current_sid)
    ) is False


@pytest.mark.parametrize(
    ("current_sid", "rule_sid", "rights"),
    [
        (OWNER_SID, OWNER_SID, MODIFY),
        (CODEX_SID, CODEX_SID, FULL_CONTROL),
    ],
)
def test_execution_identity_requires_its_approved_permission(
    current_sid: str, rule_sid: str, rights: int
) -> None:
    snapshot = _approved_acl_snapshot(current_sid=current_sid)
    rules = snapshot["rules"]
    assert isinstance(rules, list)
    next(rule for rule in rules if rule["sid"] == rule_sid)["rights"] = rights
    assert target_backup.validate_backup_acl_snapshot(snapshot) is False


def test_username_claim_cannot_override_actual_token_sid() -> None:
    assert target_backup.validate_backup_acl_snapshot(
        _approved_acl_snapshot(
            current_sid="S-1-5-21-999-888-777-1000",
            username="LAPTOP-HO02CJ3C\\suryabhansingh",
            identity="LAPTOP-HO02CJ3C\\suryabhansingh",
        )
    ) is False


def test_missing_backup_directory_fails_without_creating_it(tmp_path: Path) -> None:
    destination = tmp_path / "missing-backups"
    with pytest.raises(target_backup.TargetBackupError, match="backup_directory_missing"):
        target_backup.preflight_backup_directory(destination, repository_root=tmp_path)
    assert not destination.exists()


def test_unprotected_acl_fails_preflight_without_changing_acl_or_contents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "backups"
    destination.mkdir()
    repository = tmp_path / "repository"
    repository.mkdir()
    sentinel = destination / "keep.dump"
    sentinel.write_bytes(b"preserve")
    monkeypatch.setattr(target_backup, "verify_backup_directory_acl", lambda _path: False)

    with pytest.raises(target_backup.TargetBackupError, match="backup_acl_unverified"):
        target_backup.preflight_backup_directory(destination, repository_root=repository)

    assert sentinel.read_bytes() == b"preserve"
    assert list(destination.iterdir()) == [sentinel]


def test_backup_cli_uses_read_only_preflight_without_acl_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    config = _config(tmp_path, backup_directory=tmp_path / "existing-backups")
    config.backup_directory.mkdir()
    (config.backup_directory / "keep.txt").write_text("preserve", encoding="utf-8")
    monkeypatch.setattr(
        target_backup,
        "_backup_configuration_from_environment",
        lambda _root: config,
    )
    monkeypatch.setattr(
        target_backup,
        "preflight_backup_directory",
        lambda *_args, **_kwargs: (
            calls.append("preflight"),
            (_ for _ in ()).throw(target_backup.TargetBackupError("backup_acl_unverified")),
        ),
    )
    monkeypatch.setattr(
        target_backup,
        "prepare_backup_directory",
        lambda *_args, **_kwargs: pytest.fail("CLI invoked ACL-mutating preparation"),
        raising=False,
    )
    monkeypatch.setattr(
        target_backup,
        "_target_id_is_expected",
        lambda: pytest.fail("target accessed before test preflight"),
    )

    assert target_backup.main(["--confirm-target-backup"]) == 2
    assert calls == ["preflight"]
    assert (config.backup_directory / "keep.txt").read_text(encoding="utf-8") == "preserve"


def test_acl_validation_does_not_change_existing_backup_contents(tmp_path: Path) -> None:
    destination = tmp_path / "backups"
    destination.mkdir()
    repository = tmp_path / "repository"
    repository.mkdir()
    sentinel = destination / "existing.dump"
    sentinel.write_bytes(b"existing user backup")
    before = sentinel.read_bytes()
    with pytest.raises(target_backup.TargetBackupError, match="backup_acl_unverified"):
        target_backup.preflight_backup_directory(destination, repository_root=repository)
    assert sentinel.read_bytes() == before


def test_preflight_write_probe_preserves_existing_backup_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "backups"
    destination.mkdir()
    repository = tmp_path / "repository"
    repository.mkdir()
    sentinel = destination / "existing.dump"
    sentinel.write_bytes(b"existing user backup")
    monkeypatch.setattr(target_backup, "verify_backup_directory_acl", lambda _path: True)

    target_backup.preflight_backup_directory(
        destination, repository_root=repository
    )

    assert sentinel.read_bytes() == b"existing user backup"
    assert list(destination.iterdir()) == [sentinel]


def test_target_script_runs_through_secret_only_helper_and_cleans_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    removed: list[tuple[str, str]] = []

    monkeypatch.setattr(
        target_backup, "_create_target_helper", lambda: ("a" * 64, "helper")
    )
    monkeypatch.setattr(
        target_backup,
        "_remove_exact_container",
        lambda cid, name: removed.append((cid, name)),
    )

    def fake_docker(args: list[str], *, input_bytes: bytes | None = None):
        calls.append(args)
        assert input_bytes is None
        return SimpleNamespace(returncode=0, stdout=b"verified", stderr=b"")

    monkeypatch.setattr(target_backup, "_docker", fake_docker)
    assert target_backup._target_script("read-only query") == b"verified"
    assert any(args[:3] == ["start", "a" * 64] for args in calls)
    assert any(args[:5] == ["exec", "-i", "a" * 64, "/bin/sh", "-c"] for args in calls)
    assert not any("schemapilot-target-db" in args for args in calls)
    assert removed == [("a" * 64, "helper")]


def test_target_helper_isolated_with_readonly_secret_and_tmpfs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json as json_module

    calls: list[list[str]] = []
    volume_listing = b"schemapilot_target_secrets\nschemapilot_target_data\n"
    inspect_payload = [{
        "Mounts": [{
            "Type": "volume", "Name": "schemapilot_target_secrets",
            "Destination": "/run/phase8b-secrets", "RW": False,
        }],
        "HostConfig": {
            "NetworkMode": "schemapilot-target-net", "PortBindings": {},
            "Tmpfs": {
                "/tmp": "rw,noexec,nosuid,size=8m",
                "/var/lib/postgresql/data": "rw,noexec,nosuid,size=16m",
            },
            "ReadonlyRootfs": True, "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges"],
        },
        "Config": {"User": "70:70", "Image": "postgres:16-alpine"},
    }]

    def fake_docker(args: list[str], *, input_bytes: bytes | None = None):
        calls.append(args)
        if args[:2] == ["volume", "ls"]:
            return SimpleNamespace(returncode=0, stdout=volume_listing, stderr=b"")
        if args[0] == "create":
            return SimpleNamespace(returncode=0, stdout=("b" * 64 + "\n").encode(), stderr=b"")
        if args[0] == "inspect" and args[1] == "b" * 64:
            return SimpleNamespace(
                returncode=0,
                stdout=json_module.dumps(inspect_payload).encode(),
                stderr=b"",
            )
        raise AssertionError(f"unexpected docker operation: {args[0]}")

    monkeypatch.setattr(target_backup, "_docker", fake_docker)
    container_id, name = target_backup._create_target_helper()
    assert container_id == "b" * 64
    assert name.startswith("schemapilot-target-backup-helper-")
    create_args = next(args for args in calls if args[0] == "create")
    assert "schemapilot-target-net" in create_args
    assert "--network" in create_args
    assert "--user" in create_args and "70:70" in create_args
    assert any(
        "source=schemapilot_target_secrets" in arg and "readonly" in arg
        for arg in create_args
    )
    assert not any("schemapilot_target_data" in arg for arg in create_args)


def test_target_identity_is_verified_before_backup_role_provisioning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    submitted: list[str] = []
    monkeypatch.setattr(
        target_backup,
        "_target_script",
        lambda script, **_kwargs: (submitted.append(script) or b"identity_verified"),
    )
    target_backup._verify_target_identity()
    assert len(submitted) == 1
    script = submitted[0]
    assert "target_inspector_password" in script
    assert "target_instance_uuid" in script
    assert "default_transaction_read_only=on" in script
    assert "schemapilot_target_inspector" in script
    assert "bool_and" in script
    assert "printf" in script


def test_dump_uses_temporary_target_helper_not_target_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Path, list[str]]] = []
    removed: list[str] = []
    monkeypatch.setattr(
        target_backup, "_create_target_helper", lambda: ("c" * 64, "helper")
    )
    monkeypatch.setattr(
        target_backup,
        "_remove_exact_container",
        lambda cid, _name: removed.append(cid),
    )
    monkeypatch.setattr(
        target_backup,
        "_docker",
        lambda args, **_kwargs: SimpleNamespace(
            returncode=0, stdout=b"", stderr=b""
        ),
    )
    monkeypatch.setattr(
        target_backup,
        "create_archive",
        lambda path, command: calls.append((path, command)),
    )
    destination = tmp_path / "archive.dump"

    target_backup._run_dump(destination)

    assert calls and calls[0][0] == destination
    assert "c" * 64 in calls[0][1]
    assert "schemapilot-target-db" not in calls[0][1]
    assert removed == ["c" * 64]


def test_secret_stager_accepts_docker_tmpfs_metadata_and_restricts_mounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json as json_module

    calls: list[list[str]] = []
    volumes = b"schemapilot_target_secrets\nschemapilot_target_data\n"
    created_name = ""
    details = [{
        "Mounts": [{
            "Type": "volume", "Name": "schemapilot_target_secrets",
            "Destination": "/run/phase8b-secrets", "RW": True,
        }],
        "HostConfig": {
            "NetworkMode": "none", "PortBindings": {"5432/tcp": None},
            "Tmpfs": {"/var/lib/postgresql/data": "rw,noexec,nosuid,size=16m"},
            "ReadonlyRootfs": True, "CapDrop": ["ALL"],
            "CapAdd": ["CAP_CHOWN", "CAP_FOWNER"],
            "SecurityOpt": ["no-new-privileges"],
        },
        "Config": {"User": "0:0", "Image": "postgres:16-alpine"},
    }]

    def fake_docker(args: list[str], *, input_bytes: bytes | None = None):
        nonlocal created_name
        calls.append(args)
        if args[:2] == ["volume", "ls"]:
            return SimpleNamespace(returncode=0, stdout=volumes, stderr=b"")
        if args[0] == "create":
            created_name = args[args.index("--name") + 1]
            return SimpleNamespace(returncode=0, stdout=("d" * 64 + "\n").encode(), stderr=b"")
        if args[0] == "inspect" and len(args) == 2:
            return SimpleNamespace(
                returncode=0,
                stdout=json_module.dumps(details).encode(),
                stderr=b"",
            )
        if args[0] == "inspect" and args[1] == "--format":
            return SimpleNamespace(
                returncode=0,
                stdout=("d" * 64 + "|/" + created_name).encode(),
                stderr=b"",
            )
        if args[0] == "rm":
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        raise AssertionError(f"unexpected docker operation: {args[0]}")

    monkeypatch.setattr(target_backup, "_docker", fake_docker)
    container_id, name = target_backup._create_secret_helper(read_only=False, user="0:0")
    assert container_id == "d" * 64
    assert name.startswith("schemapilot-backup-secret-")
    create_args = next(args for args in calls if args[0] == "create")
    assert "--network" in create_args and "none" in create_args
    assert "--tmpfs" in create_args
    assert "--cap-add" in create_args


def test_secret_verifier_accepts_null_capadd_from_docker_inspect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json as json_module

    calls: list[list[str]] = []
    volume_listing = b"schemapilot_target_secrets\nschemapilot_target_data\n"
    created_name = ""
    inspect_payload = [{
        "Mounts": [{
            "Type": "volume", "Name": "schemapilot_target_secrets",
            "Destination": "/run/phase8b-secrets", "RW": False,
        }],
        "HostConfig": {
            "NetworkMode": "none", "PortBindings": {},
            "Tmpfs": {"/var/lib/postgresql/data": "rw,noexec,nosuid,size=16m"},
            "ReadonlyRootfs": True, "CapDrop": ["ALL"], "CapAdd": None,
            "SecurityOpt": ["no-new-privileges"],
        },
        "Config": {"User": "70:70", "Image": "postgres:16-alpine"},
    }]

    def fake_docker(args: list[str], *, input_bytes: bytes | None = None):
        nonlocal created_name
        calls.append(args)
        if args[:2] == ["volume", "ls"]:
            return SimpleNamespace(returncode=0, stdout=volume_listing, stderr=b"")
        if args[0] == "create":
            created_name = args[args.index("--name") + 1]
            return SimpleNamespace(returncode=0, stdout=("e" * 64 + "\n").encode(), stderr=b"")
        if args[0] == "inspect" and len(args) == 2:
            return SimpleNamespace(
                returncode=0,
                stdout=json_module.dumps(inspect_payload).encode(),
                stderr=b"",
            )
        if args[0] == "inspect" and args[1] == "--format":
            return SimpleNamespace(
                returncode=0,
                stdout=("e" * 64 + "|/" + created_name).encode(),
                stderr=b"",
            )
        if args[0] == "rm":
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        raise AssertionError(f"unexpected docker operation: {args[0]}")

    monkeypatch.setattr(target_backup, "_docker", fake_docker)
    container_id, name = target_backup._create_secret_helper(read_only=True, user="70:70")
    assert container_id == "e" * 64
    assert name == created_name


def test_orphaned_verified_backup_secret_is_reused_without_rotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    role_status = "|".join(
        ["schemapilot_target", "schemapilot_target_backup", "16.15"]
        + ["t"] * 5
        + ["f"] * 4
        + ["t"] * 4
    ).encode("ascii")
    responses = [b"f", b"", role_status]

    monkeypatch.setattr(
        target_backup,
        "_target_script",
        lambda script, **_kwargs: (calls.append(script) or responses.pop(0)),
    )
    monkeypatch.setattr(target_backup, "_secret_file_exists", lambda _name: True)
    monkeypatch.setattr(
        target_backup,
        "_verify_existing_backup_secret",
        lambda: calls.append("secret-metadata-verified"),
        raising=False,
    )
    monkeypatch.setattr(
        target_backup, "_generate_backup_password",
        lambda: pytest.fail("must not rotate the existing credential"),
    )
    monkeypatch.setattr(
        target_backup, "_store_backup_password",
        lambda _password: pytest.fail("must not overwrite the existing credential"),
    )

    target_backup._ensure_backup_role()

    assert calls[0] == target_backup._ROLE_EXISTS
    assert calls[1] == "secret-metadata-verified"
    assert calls[2] == target_backup._CREATE_BACKUP_ROLE
    assert calls[3] == target_backup._VERIFY_BACKUP_ROLE
