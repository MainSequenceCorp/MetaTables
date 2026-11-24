"""Example launches migrate first and populate only when explicitly requested."""

import json
import sys
from pathlib import Path

import pytest

from metatables.examples.tutorial import __main__ as tutorial


def _local_endpoint(monkeypatch):
    """Resolve a local address in place of the hosted deployment the checkout names."""
    from metatables.client import endpoint

    def resolve():
        return endpoint.ApiEndpoint('http://127.0.0.1:18473')

    monkeypatch.setattr(endpoint, 'resolve_api_endpoint', resolve)
    # The package caches its lazy exports: once another test has read this name the
    # tutorial's import no longer reaches the module attribute replaced above.
    monkeypatch.setattr('metatables.resolve_api_endpoint', resolve, raising=False)


@pytest.mark.parametrize("target", ["Local API", "Hosted deployment"])
@pytest.mark.parametrize("root, label", [("returns", "DailyReturns"), ("volatility", "RollingVolatility")])
def test_checked_in_launch_runs_migration_seed_update_then_read(monkeypatch, target, root, label):
    from metatables.api.app import development_client
    from metatables.client import endpoint
    from metatables.examples.scripts import setup_metatables
    from metatables.examples.tutorial import operations, updaters

    project = Path(__file__).resolve().parents[2]
    launches = json.loads((project / '.vscode/launch.json').read_text())['configurations']
    launch = next(item for item in launches if item['name'] == f'MetaTables Examples: {target} - {label} root')
    events = []
    monkeypatch.setattr(development_client, 'configure_development_client', lambda path: events.append('connect'))
    _local_endpoint(monkeypatch)
    monkeypatch.setattr(setup_metatables, 'setup_metatables', lambda: events.append('migrate'))
    monkeypatch.setattr(operations, 'seed_assets', lambda: events.append('seed'))
    monkeypatch.setattr(updaters, 'run_pipeline', lambda selected: events.append(('update', selected)))

    class Result:
        def tail(self, size):
            assert size == 6
            return 'observations'

    def read_returns(symbol):
        events.append(('read', 'returns', symbol))
        return Result()

    def read_volatility(symbol):
        events.append(('read', 'volatility', symbol))
        return Result()

    monkeypatch.setattr(operations, 'read_returns', read_returns)
    monkeypatch.setattr(operations, 'read_volatility', read_volatility)
    monkeypatch.setattr(sys, 'argv', ['metatables.examples.tutorial', *launch['args']])
    tutorial.main()
    assert events == (['connect'] if target == 'Local API' else []) + ['migrate', 'seed', ('update', root), ('read', root, 'SPY')]


@pytest.mark.parametrize("root", ["returns", "volatility", "average", "together"])
def test_prepare_update_invokes_only_one_root(monkeypatch, root):
    from metatables.client import endpoint
    from metatables.examples.scripts import setup_metatables
    from metatables.examples.tutorial import operations, updaters

    events = []
    _local_endpoint(monkeypatch)
    monkeypatch.setattr(setup_metatables, 'setup_metatables', lambda: events.append('migrate'))
    monkeypatch.setattr(operations, 'seed_assets', lambda: events.append('seed'))

    def run(selected, node_job=None):
        events.append(('update', selected))
        return {'completed': True}

    monkeypatch.setattr(updaters, 'run_pipeline', run)
    monkeypatch.setattr(sys, 'argv', ['metatables.examples.tutorial', 'update', '--prepare-data', '--root', root])
    tutorial.main()
    assert events == ['migrate', 'seed', ('update', root)]


def test_failed_preparation_does_not_read_existing_results(monkeypatch):
    from metatables.client import endpoint
    from metatables.examples.scripts import setup_metatables
    from metatables.examples.tutorial import operations, updaters

    _local_endpoint(monkeypatch)
    monkeypatch.setattr(setup_metatables, 'setup_metatables', lambda: None)
    monkeypatch.setattr(operations, 'seed_assets', lambda: None)

    def fail(root):
        assert root == 'volatility'
        raise RuntimeError('Simulated DailyReturns failure')

    monkeypatch.setattr(updaters, 'run_pipeline', fail)
    monkeypatch.setattr(tutorial, 'run_step', lambda args: pytest.fail('Read ran after updater failure'))
    monkeypatch.setattr(sys, 'argv', ['metatables.examples.tutorial', 'read', '--prepare-data', '--root', 'volatility'])
    with pytest.raises(RuntimeError, match='Simulated DailyReturns failure'):
        tutorial.main()


def test_migration_failure_prevents_populating_or_running_example(monkeypatch):
    from metatables.client import endpoint
    from metatables.examples.scripts import setup_metatables

    _local_endpoint(monkeypatch)
    def fail():
        raise RuntimeError('Migration failed')
    monkeypatch.setattr(setup_metatables, 'setup_metatables', fail)
    monkeypatch.setattr(tutorial, 'run_step', lambda args: pytest.fail('Example ran after migration failure'))
    monkeypatch.setattr(sys, 'argv', ['metatables.examples.tutorial', 'read', '--prepare-data'])
    with pytest.raises(RuntimeError, match='Migration failed'):
        tutorial.main()
