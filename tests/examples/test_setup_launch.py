"""Example launches migrate first and populate only when explicitly requested."""

import json
import sys
from pathlib import Path

import pytest

from examples.tutorial import __main__ as tutorial


@pytest.mark.parametrize("target", ["Local API", "Hosted deployment"])
def test_checked_in_launch_runs_migration_seed_update_then_read(monkeypatch, target):
    from api.app import development_client
    from examples.scripts import setup_metatables
    from examples.tutorial import operations, updaters
    from metatables import endpoint

    project = Path(__file__).resolve().parents[2]
    launches = json.loads((project / '.vscode/launch.json').read_text())['configurations']
    launch = next(item for item in launches if item['name'] == f'MetaTables Examples: {target}')
    events = []
    monkeypatch.setattr(development_client, 'configure_development_client', lambda path: events.append('connect'))
    monkeypatch.setattr(endpoint, 'resolve_api_endpoint', lambda: endpoint.ApiEndpoint('http://127.0.0.1:18473'))
    monkeypatch.setattr(setup_metatables, 'setup_metatables', lambda: events.append('migrate'))
    monkeypatch.setattr(operations, 'seed_assets', lambda: events.append('seed'))
    monkeypatch.setattr(updaters, 'run_pipeline', lambda: events.append('update'))
    monkeypatch.setattr(tutorial, 'run_step', lambda args: events.append(args.step))
    monkeypatch.setattr(sys, 'argv', ['examples.tutorial', *launch['args']])
    tutorial.main()
    assert events == (['connect'] if target == 'Local API' else []) + ['migrate', 'seed', 'update', 'read']


def test_migration_failure_prevents_populating_or_running_example(monkeypatch):
    from examples.scripts import setup_metatables
    from metatables import endpoint

    monkeypatch.setattr(endpoint, 'resolve_api_endpoint', lambda: endpoint.ApiEndpoint('http://127.0.0.1:18473'))
    def fail():
        raise RuntimeError('Migration failed')
    monkeypatch.setattr(setup_metatables, 'setup_metatables', fail)
    monkeypatch.setattr(tutorial, 'run_step', lambda args: pytest.fail('Example ran after migration failure'))
    monkeypatch.setattr(sys, 'argv', ['examples.tutorial', 'read', '--prepare-data'])
    with pytest.raises(RuntimeError, match='Migration failed'):
        tutorial.main()
