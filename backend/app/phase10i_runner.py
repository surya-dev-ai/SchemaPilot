"""Authenticated private-network acceptance checks for the Phase 10I stack."""

from __future__ import annotations

import json
import os
import socket
import time
import urllib.parse
from pathlib import Path

import httpx

API = "http://phase10i-api:8000"
PREFIX = "/api/v1"


def main() -> None:
    _wait_for_api()
    with httpx.Client(follow_redirects=False, timeout=15.0) as client:
        login = client.get(f"{API}{PREFIX}/auth/login")
        _require(login.status_code == 302, "OIDC login did not redirect")
        authorization_url = login.headers["location"]
        authorization = client.get(authorization_url)
        _require(authorization.status_code == 302, "OIDC authorization did not redirect")
        callback_url = authorization.headers["location"]
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(callback_url).query)
        _require(bool(query.get("code")) and bool(query.get("state")), "OIDC code missing")
        callback = client.get(callback_url)
        _require(callback.status_code == 303, "OIDC callback failed")

        identity = client.get(f"{API}{PREFIX}/auth/me")
        _require(identity.status_code == 200, "authenticated session is unavailable")
        auth_data = identity.json()
        _require(auth_data.get("authenticated") is True, "OIDC session was not authenticated")
        _require(
            "engineer" in (auth_data.get("user") or {}).get("roles", []),
            "OIDC engineer role was not accepted",
        )
        csrf = auth_data.get("csrf_token")
        _require(isinstance(csrf, str) and len(csrf) >= 32, "CSRF token missing")

        health = client.get(f"{API}{PREFIX}/health")
        _require(health.status_code == 200, "API health endpoint failed")
        _require(
            health.json().get("target_execution_enabled") is False,
            "normal target execution is enabled",
        )
        _require(
            health.json().get("migrations_on_startup") is False,
            "application migrations are enabled",
        )

        target = client.get(f"{API}{PREFIX}/target/inspection")
        _require(target.status_code == 200, f"target inspection failed: {target.text}")
        observed = target.json()
        _require(observed.get("verified") is True, "target identity marker was not verified")
        _require(observed.get("inspection_read_only") is True, "target check was not read-only")
        _require(
            observed.get("database_name") == "schemapilot_phase10i_target",
            "unexpected target database",
        )
        _require(
            observed.get("inspector_role") == "schemapilot_target_inspector",
            "unexpected target inspector role",
        )
        _require(
            str(observed.get("postgresql_version", "")).startswith("16."),
            "target is not PostgreSQL 16",
        )
        _require(
            observed.get("privileges", {}).get("superuser") is False,
            "inspector role has superuser privileges",
        )

        run_id = os.environ.get("PHASE10I_RUN_ID", "")
        _require(bool(run_id), "run identity is missing")
        created = client.post(
            f"{API}{PREFIX}/phase10i/probe/workflows",
            json={"run_id": run_id},
            headers={"X-CSRF-Token": csrf},
        )
        _require(created.status_code == 200, f"workflow probe insert failed: {created.text}")
        workflow_id = created.json()["workflow_id"]
        reloaded = client.get(f"{API}{PREFIX}/phase10i/probe/workflows/{workflow_id}")
        _require(reloaded.status_code == 200, f"workflow probe reload failed: {reloaded.text}")
        _require(reloaded.json().get("run_id") == run_id, "persisted workflow data changed")

    _require_not_connected_to_target()
    _require(not Path("/var/run/docker.sock").exists(), "Docker socket is present in runner")
    _require(os.geteuid() != 0, "test runner is running as root")
    cap_eff = _effective_capabilities()
    _require(cap_eff == "0000000000000000", "test runner has effective Linux capabilities")

    print(
        json.dumps(
            {
                "oidc_authentication": "passed",
                "api_private_dns": "passed",
                "target_read_only_identity": "passed",
                "postgresql_version": observed["postgresql_version"],
                "target_database": observed["database_name"],
                "inspector_role": observed["inspector_role"],
                "application_workflow_persist_reload": "passed",
                "runner_target_network_isolation": "passed",
                "runner_docker_socket_absent": True,
                "runner_unprivileged": True,
                "target_execution_enabled": False,
                "application_migrations_enabled": False,
            },
            sort_keys=True,
        )
    )


def _wait_for_api() -> None:
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            response = httpx.get(f"{API}{PREFIX}/health", timeout=3.0)
            if response.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(2)
    raise SystemExit("API readiness timed out.")


def _require_not_connected_to_target() -> None:
    try:
        addresses = socket.getaddrinfo("phase10i-target", 5432, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return
    _require(not addresses, "test runner can resolve the target service DNS")


def _effective_capabilities() -> str:
    for line in Path("/proc/self/status").read_text(encoding="ascii").splitlines():
        if line.startswith("CapEff:"):
            return line.split(":", 1)[1].strip()
    return "missing"


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(message)


if __name__ == "__main__":
    main()
