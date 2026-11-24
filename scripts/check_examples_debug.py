"""Verify the checked-in Examples launch through VS Code's actual debugpy adapter."""

import json
import os
import queue
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


@contextmanager
def platform_fixture():
    from metatables.client.endpoint import deployment_name

    name = deployment_name()
    calls = []
    uid = "11111111-1111-4111-8111-111111111111"

    class Platform(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, payload):
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            target = urlsplit(self.path)
            assert target.path == '/api/v1/resource-releases/'
            assert parse_qs(target.query) == {'name': [name], 'release_kind': ['fastapi']}
            calls.append('lookup')
            self.respond([{'uid': uid, 'name': name, 'release_kind': 'fastapi'}])

        def do_POST(self):
            assert self.path == f'/api/v1/resource-releases/{uid}/resolve-runtime-access/'
            self.rfile.read(int(self.headers.get('Content-Length', 0)))
            calls.append('access')
            self.respond({
                'resource_release_uid': uid, 'release_kind': 'fastapi',
                'routing': {'state': 'routable'},
                'runtime_access': {'state': 'ready', 'can_request': True},
                'runtime_presence': {'phase': 'serving', 'replicas': {},
                                     'detail': 'Fixture', 'observed_at': '2026-09-29T00:00:00Z'},
                'access': {'mode': 'token', 'token': 'synthetic-release-token',
                           'rpc_url': 'https://fixture-api.example.test/'},
            })

    with ThreadingHTTPServer(('127.0.0.1', 0), Platform) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield {'MAINSEQUENCE_ENDPOINT': f'http://127.0.0.1:{server.server_port}',
                   'MAINSEQUENCE_ACCESS_TOKEN': 'synthetic-platform-token',
                   'MAINSEQUENCE_REFRESH_TOKEN': '', 'MAINSEQUENCE_AUTH_MODE': 'session_jwt'}, calls
        finally:
            server.shutdown()
            thread.join(timeout=3)


def check(step, target='Local API', fixture_env=None):
    project = Path(__file__).resolve().parents[1]
    raw = json.loads((project / ".vscode/launch.json").read_text())
    config = next(value for value in raw["configurations"] if value["name"] == f"MetaTables Examples: {target}")
    assert "${input:" not in json.dumps(config), "Launch still blocks on input prompts"
    config = json.loads(json.dumps(config).replace("${workspaceFolder}", str(project)))
    assert config["console"] == "internalConsole"
    assert config["internalConsoleOptions"] == "openOnSessionStart"
    libs = sorted((Path.home() / ".vscode/extensions").glob("ms-python.debugpy-*/bundled/libs"))[-1]
    environment = {"PATH": os.environ["PATH"], "HOME": str(Path.home()), "PYTHONPATH": str(libs)}
    with tempfile.TemporaryDirectory(prefix="metatables-example-debug-") as directory:
        temporary = Path(directory)
        env_file = temporary / "empty.env"
        env_file.touch()
        config["envFile"] = str(env_file)
        config['env'].update(fixture_env or {})
        config['env']['HOME'] = str(temporary)
        config["args"] = [step, "--symbol", "SPY"]
        if target == 'Local API':
            config['args'] += ["--development-client", str(temporary / "missing.json")]
        # Same module, interpreter and output configuration; no developer session is read.
        errors = temporary / 'adapter-stderr.log'
        adapter = subprocess.Popen([config["python"], "-m", "debugpy.adapter"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors.open('w'), env=environment)
        messages = queue.Queue()
        def receive():
            while True:
                headers = {}
                while True:
                    line = adapter.stdout.readline()
                    if not line:
                        return
                    if line == b"\r\n":
                        break
                    name, value = line.decode().split(":", 1)
                    headers[name.lower()] = value.strip()
                messages.put(json.loads(adapter.stdout.read(int(headers["content-length"]))))
        threading.Thread(target=receive, daemon=True).start()
        sequence = 0
        def send(command, arguments):
            nonlocal sequence
            sequence += 1
            body = json.dumps({"seq": sequence, "type": "request", "command": command, "arguments": arguments}).encode()
            adapter.stdin.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
            adapter.stdin.flush()
        outputs, exit_code = [], None
        try:
            deadline = time.monotonic() + 20
            send("initialize", {"clientID": "vscode", "adapterID": "python", "pathFormat": "path",
                "linesStartAt1": True, "columnsStartAt1": True})
            while time.monotonic() < deadline:
                try:
                    message = messages.get(timeout=max(0.1, deadline - time.monotonic()))
                except queue.Empty:
                    raise AssertionError(f"Example debugger stalled: {errors.read_text()}\n{''.join(outputs)}") from None
                if message.get("type") == "response":
                    assert message.get("success"), message.get("message", "DAP request failed")
                    if message.get("command") == "initialize":
                        send("launch", config)
                elif message.get("event") == "initialized":
                    send("configurationDone", {})
                elif message.get("event") == "output":
                    outputs.append(message["body"].get("output", ""))
                elif message.get("event") == "exited":
                    exit_code = message["body"]["exitCode"]
                elif message.get("event") == "terminated":
                    break
            else:
                raise AssertionError("Example debugger stalled for 20 seconds")
            output = "".join(outputs)
            assert f"MetaTables example: {step} (SPY)" in output, output
            if step == "preview":
                assert exit_code == 0 and "69" in output and "66" in output, output
            elif step == 'connect':
                assert exit_code == 0 and 'https://fixture-api.example.test' in output, output
                assert 'from API workflow' in output, output
            else:
                assert exit_code == 2 and "Start or restart" in output, output
                assert "Traceback" not in output, output
            print(f"{target} / {step}: received expected Debug Console output (exit {exit_code})")
        finally:
            adapter.terminate()
            try:
                adapter.wait(timeout=3)
            except subprocess.TimeoutExpired:
                adapter.kill()
                adapter.wait()


if __name__ == "__main__":
    check("preview")
    check("read")
    check('preview', 'Hosted deployment')
    with platform_fixture() as (fixture_env, calls):
        check('connect', 'Hosted deployment', fixture_env)
    assert calls == ['lookup', 'access'], calls
