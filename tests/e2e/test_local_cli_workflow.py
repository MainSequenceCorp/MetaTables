"""Manual local integration check: real processes, SDK HTTP and temporary SQLite."""

import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import pytest
import requests


@pytest.mark.parametrize('with_admin', [False, True])
def test_local_cli_bootstrap_migrate_write_read_restart(tmp_path, with_admin):
    admin = os.environ.get('METATABLES_TEST_ADMIN_PATH')
    if with_admin and not admin:
        pytest.skip('Set METATABLES_TEST_ADMIN_PATH to a prepared Admin checkout for the Vite check.')
    root = Path(__file__).resolve().parents[2]
    project = tmp_path / 'application'
    project.mkdir()
    for name in ('api', 'examples'):
        package = project / name
        package.mkdir()
        (package / '__init__.py').write_text(
            f'raise AssertionError("MetaTables imported the consuming application\'s {name} package")\n'
        )
    for args in (['init', '-b', 'local-test'], ['-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test', 'commit', '--allow-empty', '-m', 'Fixture'], ['remote', 'add', 'origin', 'https://example.test/local/application.git']):
        subprocess.run(['git', *args], cwd=project, check=True, capture_output=True)
    (project / 'configuration.yaml').write_text('local_credentials:\n  provider: file\n  key_directory: .local/keys\n')
    user = dict(uid=str(uuid4()), is_active=True, username='fixture', email='fixture@example.test',
                is_organization_admin=True, active_team_uids=[], date_joined='2026-01-01T00:00:00Z',
                api_request_limit=100, mfa_enabled=False)
    calls = []
    class Platform(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            calls.append(self.path)
            body = json.dumps(user if self.path == '/api/v1/users/me/' else {'detail': 'Unexpected fixture URL'}).encode()
            self.send_response(200 if self.path == '/api/v1/users/me/' else 404)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    def free_port():
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            return probe.getsockname()[1]
    api_port, admin_port = free_port(), free_port()
    env = {'PATH': os.environ['PATH'], 'HOME': str(tmp_path),
           'METATABLES_LOCAL_STORAGE_DIR': str(tmp_path / 'storage'),
           'MAINSEQUENCE_AUTH_MODE': 'jwt', 'PYTHONUNBUFFERED': '1'}
    # A wheel smoke run deliberately has no source import path.
    if not os.environ.get('METATABLES_SOURCE_CHECKOUT'):
        env['PYTHONPATH'] = f'{root}:{root / "src"}'
    def cli(*args, success=True):
        result = subprocess.run([sys.executable, '-m', 'metatables.cli.app', *args], cwd=project,
                                env=env, capture_output=True, text=True, timeout=45)
        assert (result.returncode == 0) == success, result.stdout + result.stderr
        return result
    cli('init', '--local')
    before = (project / 'configuration.yaml').read_bytes()
    cli('init', '--local')
    assert (project / 'configuration.yaml').read_bytes() == before
    assert not (tmp_path / 'storage').exists()
    connection = tmp_path / 'storage/server.json'
    with ThreadingHTTPServer(('127.0.0.1', 0), Platform) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        (project / '.env').write_text(f'MAINSEQUENCE_ENDPOINT=http://127.0.0.1:{server.server_port}\nMAINSEQUENCE_ACCESS_TOKEN=synthetic-access\nMAINSEQUENCE_REFRESH_TOKEN=synthetic-refresh\n')
        try:
            for iteration in range(2):
                log = tmp_path / f'launcher-{iteration}.log'
                command = [sys.executable, '-m', 'metatables.cli.app', 'serve', '--local', '--sdk-session-source', 'vscode', '--port', str(api_port), '--no-open-browser']
                if with_admin:
                    command += ['--admin-path', admin, '--admin-port', str(admin_port)]
                with log.open('w') as output:
                    process = subprocess.Popen(command, cwd=project, env=env, stdout=output, stderr=output)
                    try:
                        deadline = time.monotonic() + 35
                        ready = 'Admin ready:' if with_admin else 'MetaTables runtime ready: local'
                        while ready not in log.read_text() and process.poll() is None and time.monotonic() < deadline:
                            time.sleep(0.1)
                        assert ready in log.read_text(), log.read_text()
                        assert connection.exists()
                        duplicate = cli('serve', '--local', '--sdk-session-source', 'vscode', '--port', str(free_port()), '--no-open-browser')
                        assert f'MetaTables API already running: http://127.0.0.1:{api_port}' in duplicate.stdout
                        status = json.loads(cli('--local', 'runtime', 'status').stdout)
                        assert status['bootstrap']['status'] == ('migration_required' if iteration == 0 else 'ready')
                        if with_admin:
                            browser = requests.get(f'http://127.0.0.1:{admin_port}/api/runtime-context/', timeout=5)
                            assert browser.status_code == 200, browser.text
                            assert browser.json()['bootstrap']['status'] == status['bootstrap']['status']
                        if iteration == 0:
                            cli('--local', 'runtime', 'initialize')
                            cli('--local', 'migrations', 'upgrade', '--provider', 'unapproved', success=False)
                            cli('--local', 'migrations', 'upgrade', '--provider', 'metatables.examples.local_app.migrations:migration')
                        else:
                            # Read the previous row before running the idempotent writer again.
                            read = subprocess.run([sys.executable, '-m', 'metatables.examples.local_app', '--read-only'], cwd=project, env=env, capture_output=True, text=True, timeout=15)
                            assert read.returncode == 0, read.stderr
                            assert json.loads(read.stdout) == [{'key': 'hello', 'message': 'My local MetaTables application'}]
                        example = subprocess.run([sys.executable, '-m', 'metatables.examples.local_app'], cwd=project, env=env, capture_output=True, text=True, timeout=30)
                        assert example.returncode == 0, example.stdout + example.stderr
                        assert json.loads(example.stdout) == [{'key': 'hello', 'message': 'My local MetaTables application'}]
                        assert 'metatables_local_example__note' in cli('--local', 'meta-table', 'list').stdout
                        assert requests.get(f'http://127.0.0.1:{api_port}/runtime-context/', timeout=5).status_code == 401
                    finally:
                        process.terminate()
                        try:
                            process.wait(timeout=15)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=5)
                    assert process.returncode == 0, log.read_text()
                    assert not connection.exists()
                    for port in ([api_port, admin_port] if with_admin else [api_port]):
                        with socket.socket() as probe:
                            assert probe.connect_ex(('127.0.0.1', port)) != 0
            assert all(path == '/api/v1/users/me/' for path in calls)
        finally:
            server.shutdown()
            thread.join(timeout=3)
    cli('--local', 'runtime', 'status', success=False)
