from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "docker-compose.target.yml"
TIMESTAMPS = ROOT / "docker" / "target" / "init" / "30_deterministic_timestamps.sql"
ROLE_SETUP = ROOT / "docker" / "target" / "init" / "40_roles_identity.sh"
CANONICAL_SCHEMA = ROOT / "backend" / "app" / "demo" / "sql" / "schema.sql"
CANONICAL_SEED = ROOT / "backend" / "app" / "demo" / "sql" / "seed.sql"


def test_target_compose_is_a_dedicated_loopback_only_postgres_service() -> None:
    compose = COMPOSE.read_text(encoding="utf-8")

    assert "container_name: schemapilot-target-db" in compose
    assert "image: postgres:16-alpine" in compose
    assert "POSTGRES_DB: schemapilot_target" in compose
    assert "POSTGRES_USER: schemapilot_target_bootstrap" in compose
    assert '"127.0.0.1:5436:5432"' in compose
    assert "restart: unless-stopped" in compose
    assert "name: schemapilot_target_data" in compose
    assert "name: schemapilot-target-net" in compose
    assert "pg_isready" in compose
    assert "app-db" not in compose
    assert "demo-db" not in compose
    assert "sandbox-db" not in compose


def test_target_compose_uses_external_managed_secret_and_init_volumes() -> None:
    compose = COMPOSE.read_text(encoding="utf-8")
    role_setup = ROLE_SETUP.read_text(encoding="utf-8")

    assert "POSTGRES_PASSWORD_FILE: /run/phase8b-secrets/target_bootstrap_password" in compose
    assert (
        "source: target_secrets\n"
        "        target: /run/phase8b-secrets\n"
        "        read_only: true"
    ) in compose
    assert (
        "source: target_init\n"
        "        target: /docker-entrypoint-initdb.d\n"
        "        read_only: true"
    ) in compose
    assert "target_bootstrap_password" in compose
    assert "/run/phase8b-secrets/target_inspector_password" in role_setup
    assert "/run/phase8b-secrets/target_instance_uuid" in role_setup
    assert "POSTGRES_PASSWORD:" not in compose
    assert "SCHEMAPILOT_TARGET_SECRET_DIR" not in compose
    assert "C:/Users/" not in compose


def test_target_compose_uses_existing_data_and_external_managed_volumes() -> None:
    compose = COMPOSE.read_text(encoding="utf-8")

    assert "source: target_data\n        target: /var/lib/postgresql/data" in compose
    assert "source: target_secrets" in compose
    assert "source: target_init" in compose
    assert "name: schemapilot_target_data" in compose
    assert "name: schemapilot_target_secrets" in compose
    assert "name: schemapilot_target_init" in compose
    assert compose.count("external: true") >= 3


def test_target_compose_keeps_safety_boundaries_and_creates_no_executor() -> None:
    compose = COMPOSE.read_text(encoding="utf-8").lower()
    role_setup = ROLE_SETUP.read_text(encoding="utf-8").lower()

    assert "schemapilot_target_execution_enabled: \"true\"" not in compose
    assert "schemapilot_allow_app_migrations: \"true\"" not in compose
    assert "schemapilot_target_execution_enabled=true" not in compose
    assert "schemapilot_allow_app_migrations=true" not in compose
    assert "schemapilot_target_executor" not in role_setup


def test_target_uses_the_canonical_bookstore_schema_and_seed() -> None:
    compose = COMPOSE.read_text(encoding="utf-8")
    schema = CANONICAL_SCHEMA.read_text(encoding="utf-8")
    seed = CANONICAL_SEED.read_text(encoding="utf-8")

    assert "source: target_init" in compose
    assert "CREATE TABLE bookstore.users" in schema
    assert "CREATE TABLE bookstore.inventory_movements" in schema
    assert "INSERT INTO bookstore.users" in seed
    assert "SKU-RARE-003" in seed


def test_target_seed_has_fixed_timestamp_values() -> None:
    timestamps = TIMESTAMPS.read_text(encoding="utf-8")

    for table, column in (
        ("users", "created_at"),
        ("addresses", "created_at"),
        ("orders", "placed_at"),
        ("payments", "recorded_at"),
        ("reviews", "created_at"),
        ("inventory_movements", "recorded_at"),
    ):
        assert f"UPDATE bookstore.{table}" in timestamps
        assert column in timestamps
    assert "2026-01-01" in timestamps
    assert "now()" not in timestamps.lower()


def test_inspector_role_is_read_only_and_lacks_admin_privileges() -> None:
    role_setup = ROLE_SETUP.read_text(encoding="utf-8").lower()

    assert "create role schemapilot_target_inspector" in role_setup
    assert "\n    login\n" in role_setup
    assert "nosuperuser" in role_setup
    assert "nocreatedb" in role_setup
    assert "nocreaterole" in role_setup
    assert "noreplication" in role_setup
    assert "grant connect on database schemapilot_target" in role_setup
    assert "grant usage on schema bookstore" in role_setup
    assert "grant select on all tables in schema bookstore" in role_setup
    assert "grant select on all sequences in schema bookstore" in role_setup
    assert "default_transaction_read_only" in role_setup
    assert "grant insert" not in role_setup
    assert "grant update" not in role_setup
    assert "grant delete" not in role_setup


def test_target_identity_is_persisted_and_read_only_to_inspector() -> None:
    role_setup = ROLE_SETUP.read_text(encoding="utf-8").lower()

    assert "schemapilot_metadata.target_instance" in role_setup
    assert "target_instance_uuid" in role_setup
    assert "grant select on table schemapilot_metadata.target_instance" in role_setup
    assert "grant insert" not in role_setup
    assert "grant update" not in role_setup
    assert "grant delete" not in role_setup


def test_identity_initializer_validates_secret_bytes_without_exporting_them() -> None:
    role_setup = ROLE_SETUP.read_text(encoding="utf-8")

    assert "/run/phase8b-secrets/target_inspector_password" in role_setup
    assert "/run/phase8b-secrets/target_instance_uuid" in role_setup
    assert "export SCHEMAPILOT_TARGET_INSPECTOR_PASSWORD" not in role_setup
    assert "export SCHEMAPILOT_TARGET_INSTANCE_UUID" not in role_setup
    assert "LC_ALL=C" in role_setup
    assert "wc -c" in role_setup
    assert "*[!A-Za-z0-9_+=/-]*" in role_setup
    assert "target_instance_uuid" in role_setup
