"""Disabled commands fail before resolving endpoints, reserving tables, or issuing credentials."""
import pytest
from typer.testing import CliRunner

from metatables.cli.app import app


@pytest.mark.parametrize('arguments', [
    ['current'], ['upgrade', 'head'], ['downgrade', 'base'],
    ['revision'], ['revision', '--sqlalchemy-url', 'sqlite:///must-not-be-created.db'],
])
def test_database_migrations_fail_before_transport_or_provider_loading(monkeypatch, arguments):
    def forbidden(*args, **kwargs):
        pytest.fail('Disabled command must not perform preparation or transport')
    monkeypatch.setattr('metatables.runtime_context.get_runtime_context', forbidden)
    monkeypatch.setattr('metatables.cli.migrations._load_migration', forbidden)
    result = CliRunner().invoke(app, ['migrations', *arguments])
    assert result.exit_code != 0
    assert 'API-mediated' in result.output
