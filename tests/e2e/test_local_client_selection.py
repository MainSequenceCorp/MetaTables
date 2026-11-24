"""Local selection is scoped, process-bound, and never discovers a hosted target."""

import json
import os
import subprocess

import pytest
from typer.testing import CliRunner

from metatables.cli.app import app
from metatables.local.connection import publish_development_client, server_file


@pytest.fixture
def project(tmp_path, monkeypatch):
    subprocess.run(['git', 'init', str(tmp_path)], check=True, capture_output=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('METATABLES_API_URL', 'http://127.0.0.1:18500')
    monkeypatch.setenv('METATABLES_LOCAL_TOKEN', 'original')
    monkeypatch.setenv('METATABLES_LOCAL_STORAGE_DIR', str(tmp_path / 'storage'))
    return tmp_path


def test_global_local_scope_restores_original_target_and_sdk_session(project, monkeypatch):
    from mainsequence.cli import config

    from metatables.client import runtime
    from metatables.client.endpoint import get_api_url

    publish_development_client(server_file(), port=18479, token='x' * 48)
    monkeypatch.setattr(config, 'get_tokens', lambda: pytest.fail('Local client must not load SDK credentials'))
    def status():
        assert get_api_url() == 'http://127.0.0.1:18479'
        assert os.environ['METATABLES_LOCAL_TOKEN'] == 'x' * 48
        return {'bootstrap': {'status': 'migration_required'}}
    monkeypatch.setattr(runtime, 'get_runtime_status', status)
    result = CliRunner().invoke(app, ['--local', 'runtime', 'status'])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)['bootstrap']['status'] == 'migration_required'
    assert get_api_url() == 'http://127.0.0.1:18500'
    assert os.environ['METATABLES_LOCAL_TOKEN'] == 'original'


@pytest.mark.parametrize('problem', ['missing', 'pid_reused'])
def test_invalid_local_connection_never_runs_client_operation(project, monkeypatch, problem):
    from metatables.client import runtime
    monkeypatch.setattr(runtime, 'get_runtime_status', lambda: pytest.fail('Invalid connection reached transport'))
    if problem != 'missing':
        path = server_file()
        publish_development_client(path, port=18479, token='secret-' * 8)
        values = json.loads(path.read_text())
        values.update({'process_created': 1.0})
        path.write_text(json.dumps(values))
    result = CliRunner().invoke(app, ['--local', 'runtime', 'status'])
    assert result.exit_code != 0
    assert 'Start or restart' in result.output
    assert 'secret-' not in result.output
    assert os.environ['METATABLES_API_URL'] == 'http://127.0.0.1:18500'


def test_upgrade_accepts_application_reference_and_revision(monkeypatch):
    from metatables.client.runtime import upgrade_application
    calls = []
    def run(provider, **kwargs):
        calls.append((provider, kwargs))
        return {'ok': True}
    monkeypatch.setattr('metatables.migrations.runner.run_migration', run)
    result = CliRunner().invoke(app, ['migrations', 'upgrade', '0001', '--provider', 'ledger.migrations:migration'])
    assert result.exit_code == 0, result.output
    assert calls[-1][0] == 'ledger.migrations:migration'
    assert calls[-1][1]['revision'] == '0001'
    assert upgrade_application('ledger.migrations:migration', revision='0002') == {'ok': True}
    assert calls[-1][1]['revision'] == '0002'


def test_every_checkout_connects_to_the_one_running_api(project, tmp_path, monkeypatch):
    from metatables.local.connection import configure_local_client
    publish_development_client(server_file(), port=18479, token='x' * 48)
    other = tmp_path / 'other-application'
    other.mkdir()
    subprocess.run(['git', 'init', str(other)], check=True, capture_output=True)
    monkeypatch.chdir(other)
    assert configure_local_client() == 'http://127.0.0.1:18479'


def test_second_serve_reports_the_running_api_instead_of_starting(project, monkeypatch):
    from metatables.cli import local
    publish_development_client(server_file(), port=18479, token='x' * 48, admin_port=19479)
    monkeypatch.setattr(local, 'check_ports', lambda ports: pytest.fail('A second API must not start'))
    result = CliRunner().invoke(app, ['serve', '--local', '--admin', '--no-open-browser'])
    assert result.exit_code == 0, result.output
    assert 'MetaTables API already running: http://127.0.0.1:18479' in result.output
    assert 'Admin: http://127.0.0.1:19479' in result.output
