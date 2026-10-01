"""Local selection is scoped, process-bound, and never discovers a hosted target."""

import json
import os
import subprocess

import pytest
from typer.testing import CliRunner

from metatables.cli.app import app
from metatables.local_connection import CLIENT_FILE, publish_development_client


@pytest.fixture
def project(tmp_path, monkeypatch):
    subprocess.run(['git', 'init', str(tmp_path)], check=True, capture_output=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('METATABLES_API_URL', 'https://original.example')
    monkeypatch.setenv('METATABLES_LOCAL_TOKEN', 'original')
    return tmp_path


def test_global_local_scope_restores_original_target_and_sdk_session(project, monkeypatch):
    from mainsequence.cli import config

    from metatables import runtime
    from metatables.endpoint import get_api_url

    publish_development_client(project, port=18479, token='x' * 48)
    monkeypatch.setattr(config, 'get_tokens', lambda: pytest.fail('Local client must not load SDK credentials'))
    def status():
        assert get_api_url() == 'http://127.0.0.1:18479'
        assert os.environ['METATABLES_LOCAL_TOKEN'] == 'x' * 48
        return {'bootstrap': {'status': 'migration_required'}}
    monkeypatch.setattr(runtime, 'get_runtime_status', status)
    result = CliRunner().invoke(app, ['--local', 'runtime', 'status'])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)['bootstrap']['status'] == 'migration_required'
    assert get_api_url() == 'https://original.example'
    assert os.environ['METATABLES_LOCAL_TOKEN'] == 'original'


@pytest.mark.parametrize('problem', ['missing', 'pid_reused', 'different_project'])
def test_invalid_local_connection_never_runs_client_operation(project, monkeypatch, problem):
    from metatables import runtime
    monkeypatch.setattr(runtime, 'get_runtime_status', lambda: pytest.fail('Invalid connection reached transport'))
    if problem != 'missing':
        publish_development_client(project, port=18479, token='secret-' * 8)
        path = project / CLIENT_FILE
        values = json.loads(path.read_text())
        values.update({'process_created': 1.0} if problem == 'pid_reused' else {'project_root': '/different'})
        path.write_text(json.dumps(values))
    result = CliRunner().invoke(app, ['--local', 'runtime', 'status'])
    assert result.exit_code != 0
    assert 'Start or restart' in result.output
    assert 'secret-' not in result.output
    assert os.environ['METATABLES_API_URL'] == 'https://original.example'


def test_upgrade_accepts_application_reference_and_revision(monkeypatch):
    from metatables.runtime import upgrade_application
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
