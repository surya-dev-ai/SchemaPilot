import pytest
import uuid
import time
import subprocess
import os
import httpx
from app.services.workflow_store import Settings, metadata_session, create_workflow, approve_target
from app.db.models import ExecutionLedger, ReconciliationAudit
from sqlalchemy import select

# ----------------------------------------------------------------------
# Helper: start a tiny Python proxy container that listens on a TCP port,
# forwards the request to the real API, reads the full upstream response
# (handling Content‑Length or chunked transfer), then closes the downstream
# socket without sending anything back. The proxy stays alive for the whole
# test and is bound only to 127.0.0.1:12345.
# ----------------------------------------------------------------------
def start_proxy_container(workflow_id: str, token: str) -> str:
    # Write proxy script to a temporary file
    script = """
import os, socket, re, sys
LISTEN_PORT = 12345
API_HOST = os.getenv('API_HOST')
API_PORT = int(os.getenv('API_PORT', '8000'))
TOKEN = os.getenv('TOKEN')
WORKFLOW = os.getenv('WORKFLOW')

def forward_one(conn):
    # Read request headers
    data = b''
    while b'\r\n\r\n' not in data:
        chunk = conn.recv(4096)
        if not chunk:
            return
        data += chunk
    header_end = data.find(b'\r\n\r\n') + 4
    headers = data[:header_end]
    body = data[header_end:]
    # Read any remaining body based on Content‑Length
    match = re.search(br'Content-Length:\s*(\d+)', headers, re.IGNORECASE)
    if match:
        length = int(match.group(1))
        while len(body) < length:
            chunk = conn.recv(4096)
            if not chunk:
                break
            body += chunk
    # Ensure Authorization header is present (client already sends it)
    # Ensure Connection: close so API terminates the response
    if not re.search(br'Connection:\s*close', headers, re.IGNORECASE):
        headers = headers.replace(b'\r\n\r\n', b'\r\nConnection: close\r\n\r\n')
    # Forward exact request to API
    api = socket.create_connection((API_HOST, API_PORT))
    api.sendall(headers + body)
    # Read response headers
    resp = b''
    while b'\r\n\r\n' not in resp:
        chunk = api.recv(4096)
        if not chunk:
            break
        resp += chunk
    resp_header_end = resp.find(b'\r\n\r\n') + 4
    resp_headers = resp[:resp_header_end]
    resp_body = resp[resp_header_end:]
    # Determine how to read the rest of the response body
    cl_match = re.search(br'Content-Length:\s*(\d+)', resp_headers, re.IGNORECASE)
    if cl_match:
        cl = int(cl_match.group(1))
        while len(resp_body) < cl:
            chunk = api.recv(4096)
            if not chunk:
                break
            resp_body += chunk
    elif re.search(br'Transfer-Encoding:\s*chunked', resp_headers, re.IGNORECASE):
        # Read chunked body until terminating 0‑size chunk
        while True:
            # Ensure we have a full size line
            if b'\r\n' not in resp_body:
                more = api.recv(4096)
                if not more:
                    break
                resp_body += more
                continue
            size_line, rest = resp_body.split(b'\r\n', 1)
            size = int(size_line.strip(), 16)
            if size == 0:
                break
            # Read the chunk data plus trailing CRLF
            needed = size + 2
            while len(rest) < needed:
                more = api.recv(4096)
                if not more:
                    break
                rest += more
            resp_body = rest[needed:]
    # Discard remaining data
    api.close()
    # Log the upstream status line for external verification
    sys.stdout.buffer.write(resp_headers.split(b'\r\n', 1)[0] + b'\n')
    sys.stdout.flush()
    # Drop downstream connection without replying
    try:
        conn.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass
    conn.close()

def main():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(('0.0.0.0', LISTEN_PORT))
    s.listen(5)
    while True:
        conn, _ = s.accept()
        forward_one(conn)

if __name__ == '__main__':
    main()
"""
    # Write temporary script file
    script_path = os.path.abspath('proxy_temp.py')
    with open(script_path, 'w') as f:
        f.write(script)
    # Unique container name
    name = f"lost-proxy-{uuid.uuid4().hex[:8]}"
    network_name = "schemapilot-phase10i-first-20261110-1602-a9b2c25a_api-test"
    api_container = "schemapilot-phase10i-first-20261110-1602-a9b2c25a-api-1"
    cmd = [
        "docker", "run", "-d",
        "--name", name,
        "--network", network_name,
        "-p", "127.0.0.1:12345:12345",
        "-v", f"{script_path}:/proxy.py",
        "-e", f"API_HOST={api_container}",
        "-e", "API_PORT=8000",
        "-e", f"TOKEN={token}",  # token not used by proxy but kept for completeness
        "-e", f"WORKFLOW={workflow_id}",
        "python:3.13-alpine",
        "sh", "-c", "python /proxy.py",
    ]
    subprocess.check_call(cmd)
    # Give container a moment to start
    time.sleep(1)
    return name

# ----------------------------------------------------------------------
@pytest.fixture(scope="module")
def workflow_id(settings: Settings):
    wf = create_workflow(
        settings,
        proposal=None,
        assessment=None,
        report=None,
        rollback=None,
        principal=None,
    )
    approve_target(
        settings,
        workflow_id=wf.id,
        target_reference="phase10i-target:5432",
        approver_identity="test_user",
    )
    return wf.id

# ----------------------------------------------------------------------
def test_lost_response_real_network(settings: Settings, workflow_id: str):
    token = "test-oidc-token"
    proxy_name = start_proxy_container(workflow_id, token)
    try:
        proxy_url = f"http://127.0.0.1:12345/phase10i/execute/{workflow_id}"
        with httpx.Client(timeout=5) as http:
            # Execution request – expect transport error because proxy drops response
            with pytest.raises(httpx.TransportError):
                http.post(proxy_url, headers={"Authorization": f"Bearer {token}"}, json={})
        # Verify upstream response was successful (200 OK) via proxy logs
        logs = subprocess.check_output(["docker", "logs", proxy_name], text=True)
        assert "HTTP/1.1 200 OK" in logs
        # Ledger entry check (same DB as API)
        with metadata_session(settings) as sess:
            ledger = sess.scalars(
                select(ExecutionLedger).where(ExecutionLedger.workflow_id == workflow_id)
            ).all()
            assert len(ledger) == 1
            assert ledger[0].status == "committed"
        # Use the proxy for all further API calls
        # 1) Inspect target schema version
        with httpx.Client() as http:
            resp = http.get(f"http://127.0.0.1:12345/target/inspect/phase10i-target:5432", headers={"Authorization": f"Bearer {token}"})
            assert resp.status_code == 200
            schema = resp.json()
            assert schema["version"] == "v1"
        # 2) Reconcile – should detect already‑committed migration
        with httpx.Client() as http:
            recon = http.post(f"http://127.0.0.1:12345/phase10j/{workflow_id}", headers={"Authorization": f"Bearer {token}"})
            assert recon.status_code == 200
            payload = recon.json()
            assert payload["outcome"] == "RECONCILED_COMMITTED"
        # 3) Second execution attempt – should be rejected (409)
        with httpx.Client() as http:
            second = http.post(
                f"http://127.0.0.1:12345/phase10i/execute/{workflow_id}",
                headers={"Authorization": f"Bearer {token}"},
                json={},
            )
            assert second.status_code == 409
            assert "already committed" in second.json()["detail"].lower()
        # 4) Audit row verification
        with metadata_session(settings) as sess:
            audit = sess.scalars(
                select(ReconciliationAudit).where(ReconciliationAudit.workflow_id == workflow_id)
            ).first()
            assert audit is not None
            assert audit.outcome == "RECONCILED_COMMITTED"
            details = audit.details
            assert details["workflow_id"] == workflow_id
            assert details["target_reference"] == "phase10i-target:5432"
    finally:
        subprocess.run(["docker", "stop", proxy_name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
