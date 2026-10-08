"""Local startup through real SDK HTTP/auth/model parsing with synthetic sessions."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import pytest

STARTUP = """
import socket
from fastapi.testclient import TestClient
from metatables.api.app.main import create_app
from metatables.api.app.runtime import RuntimeConfig

with socket.socket() as listener:
    listener.bind(('127.0.0.1', 0))
    listener.listen(128)
    port = listener.getsockname()[1]
    config = RuntimeConfig(local_mode=True, bind_host='127.0.0.1', bind_port=port,
                           listener_fd=listener.fileno(), local_token='t' * 48)
    with TestClient(create_app(config), base_url=f'http://127.0.0.1:{port}',
                    client=('127.0.0.1', 50000),
                    headers={'X-MetaTables-Local-Token': 't' * 48}) as client:
        context = client.get('/runtime-context/').json()
        assert context['bootstrap']['status'] == 'migration_required'
        assert client.post('/runtime-bootstrap/migrate/').status_code == 200
        response = client.get('/meta-tables/')
        assert response.status_code == 200, response.text
        assert response.json()['count'] == 0
        print('STARTUP_OK')
"""


@pytest.mark.parametrize("case", ["valid", "refresh_accepted", "refresh_rejected", "invalid_response", "invalid_git"])
def test_local_startup_with_real_sdk_session(tmp_path, case):
    user_uid = str(uuid4())
    user = {
        "uid": user_uid, "is_active": True, "username": "fixture", "email": "fixture@example.test",
        "is_organization_admin": True, "active_team_uids": [],
        "date_joined": "2026-01-01T00:00:00Z", "api_request_limit": 100, "mfa_enabled": False,
    }
    calls = []

    class Platform(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            calls.append(("GET", self.path, self.headers.get("Authorization")))
            if self.path != "/api/v1/users/me/":
                self.respond(404, {"detail": "Unexpected fixture URL"})
            elif case == "refresh_rejected" or (case == "refresh_accepted" and len(calls) == 1):
                self.respond(401, {"detail": "Synthetic session rejected"})
            elif case == "invalid_response":
                self.respond(200, {"uid": user_uid, "is_active": True})
            else:
                self.respond(200, user)

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            calls.append(("POST", self.path, json.loads(body)))
            if case == "refresh_accepted" and self.path == "/auth/jwt-token/token/refresh/":
                self.respond(200, {"access": "synthetic-new-access", "refresh": "synthetic-new-refresh"})
            else:
                self.respond(401, {"detail": "Synthetic refresh rejected"})

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "configuration.yaml").write_text("local_mode_available: true\nlocal_credentials:\n  provider: file\n  key_directory: .test-credential-keys\n")
    if case != "invalid_git":
        for arguments in (
            ["init", "-b", "fixture"],
            ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "--allow-empty", "-m", "Fixture"],
            ["remote", "add", "origin", "https://example.test/team/repository.git"],
        ):
            subprocess.run(["git", *arguments], cwd=checkout, check=True, capture_output=True)
    root = Path(__file__).resolve().parents[2]
    with ThreadingHTTPServer(("127.0.0.1", 0), Platform) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        environment = {
            "PATH": os.environ["PATH"], "HOME": str(tmp_path), "PYTHONPATH": f"{root}:{root / 'src'}",
            "MAINSEQUENCE_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
            "MAINSEQUENCE_AUTH_MODE": "jwt", "MAINSEQUENCE_ACCESS_TOKEN": "synthetic-access",
            "MAINSEQUENCE_REFRESH_TOKEN": "synthetic-refresh",
            "METATABLES_LOCAL_STORAGE_DIR": str(tmp_path / "storage"),
        }
        try:
            result = subprocess.run([sys.executable, "-c", STARTUP], cwd=checkout, env=environment,
                                    capture_output=True, text=True, timeout=20)
        finally:
            server.shutdown()
            worker.join(timeout=3)
    assert calls, result.stderr
    assert calls[0] == ("GET", "/api/v1/users/me/", "Bearer synthetic-access")
    if case in {"valid", "refresh_accepted"}:
        assert result.returncode == 0, result.stderr
        assert "STARTUP_OK" in result.stdout
        if case == "valid":
            assert len(calls) == 1  # Startup seeds facts reused by all API requests.
        else:
            assert calls[1:3] == [
                ("POST", "/auth/jwt-token/token/refresh/", {"refresh": "synthetic-refresh"}),
                ("GET", "/api/v1/users/me/", "Bearer synthetic-new-access"),
            ]
            assert len(calls) == 3  # SDK token refresh, then the same startup reuse.
    else:
        assert result.returncode != 0
        if case == "refresh_rejected":
            assert "Local SDK user lookup failed (HTTP 401) at /api/v1/users/me/" in result.stderr
            assert calls[1] == ("POST", "/auth/jwt-token/token/refresh/", {"refresh": "synthetic-refresh"})
        elif case == "invalid_response":
            assert "Local SDK user response failed validation" in result.stderr
            assert "is_organization_admin: missing, active_team_uids: missing" in result.stderr
        else:
            assert "Local SDK Git context is unavailable (CodeRepositoryContextError)" in result.stderr
        assert "Local SDK identity is unavailable" not in result.stderr
