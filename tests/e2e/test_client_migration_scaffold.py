"""Client-side Alembic scaffold uses the public package paths."""

from __future__ import annotations

from metatables.migrations.scaffold import scaffold_migration_package


def test_scaffold_generates_importable_metatables_paths_and_is_idempotent(tmp_path):
    kwargs = {
        "code_repository_root": tmp_path,
        "module": "example.migrations",
        "package": "example",
        "namespace": "daily-prices",
        "metadata_ref": "example.models:metadata",
    }
    first = scaffold_migration_package(**kwargs)
    assert {entry.action for entry in first.files} == {"created"}
    assert first.root == tmp_path / "src/example/migrations"
    package_init = (first.root / "__init__.py").read_text()
    assert "from metatables.migrations import" in package_init
    env = (first.root / "env.py").read_text()
    assert "from metatables.migrations.env import run_mainsequence_alembic_env" in env
    assert "example.migrations" in env
    assert (first.root / "script.py.mako").is_file()
    assert (first.root / "versions/daily_prices/__init__.py").is_file()
    second = scaffold_migration_package(**kwargs)
    assert {entry.action for entry in second.files} == {"skipped"}


def test_generated_client_alembic_environment_executes_upgrade_and_downgrade(tmp_path, monkeypatch):
    import importlib
    import sys

    from alembic import command
    from sqlalchemy import create_engine, inspect

    from metatables.migrations import alembic_config_for_provider

    first = scaffold_migration_package(code_repository_root=tmp_path, module='migration_example.migrations',
        package='migration_example', namespace='daily-prices', metadata_ref='migration_example.models:metadata',
        alembic_version_schema=None)
    package = first.root.parent
    (package / '__init__.py').touch()
    (package / 'models.py').write_text('from sqlalchemy import MetaData, Table, Column, Integer\n'
        'metadata = MetaData()\nTable("client_generated", metadata, Column("uid", Integer, primary_key=True))\n')
    monkeypatch.syspath_prepend(str(tmp_path / 'src'))
    try:
        provider = importlib.import_module('migration_example.migrations').migration
        url = f'sqlite+pysqlite:///{tmp_path / "migration.sqlite"}'
        config = alembic_config_for_provider(provider, sqlalchemy_url=url)
        config.set_main_option('sqlalchemy.echo', 'false')
        command.revision(config, message='generated example', autogenerate=True)
        command.upgrade(config, 'head')
        engine = create_engine(url)
        try:
            assert 'client_generated' in inspect(engine).get_table_names()
            command.downgrade(config, 'base')
            assert 'client_generated' not in inspect(engine).get_table_names()
        finally:
            engine.dispose()
    finally:
        for name in tuple(sys.modules):
            if name == 'migration_example' or name.startswith('migration_example.'):
                del sys.modules[name]


def test_scaffold_writes_branch_access_into_the_provider_or_says_where_it_goes(tmp_path, monkeypatch):
    """ADR 0029 and issue #119: the scaffold's builder call carries the branch's roles."""
    import importlib
    import sys

    import pytest

    def scaffold(package, **options):
        root = scaffold_migration_package(code_repository_root=tmp_path, module=f'{package}.migrations',
            package=package, namespace='daily-prices', metadata_ref=f'{package}.models:metadata',
            alembic_version_schema=None, **options).root
        (root.parent / '__init__.py').touch()
        (root.parent / 'models.py').write_text('from sqlalchemy import MetaData\nmetadata = MetaData()\n')
        return root

    declared = scaffold('branch_declared', branch_access={'Orders': 'editor', 'orders-reporting': 'data_viewer'})
    plain = scaffold('branch_plain')
    assert "branch_access={'orders': 'editor', 'orders-reporting': 'data_viewer'}," in (
        declared / '__init__.py').read_text()
    assert '# branch_access={"<namespace>": "editor"},' in (plain / '__init__.py').read_text()
    with pytest.raises(ValueError, match='never owner'):
        scaffold_migration_package(code_repository_root=tmp_path, module='branch_refused.migrations',
            package='branch_refused', namespace='daily-prices', metadata_ref='branch_refused.models:metadata',
            branch_access={'orders': 'owner'})
    assert not (tmp_path / 'src/branch_refused').exists()
    monkeypatch.syspath_prepend(str(tmp_path / 'src'))
    try:
        assert importlib.import_module('branch_declared.migrations').migration.branch_access == {
            'orders': 'editor', 'orders-reporting': 'data_viewer'}
        assert importlib.import_module('branch_plain.migrations').migration.branch_access is None
    finally:
        for name in tuple(sys.modules):
            if name.split('.')[0] in {'branch_declared', 'branch_plain'}:
                del sys.modules[name]


def test_scaffold_command_takes_branch_access_and_refuses_owner(tmp_path):
    from typer.testing import CliRunner

    from metatables.cli.app import app

    base = ['--json', 'migrations', 'scaffold', '--package', 'cli_branch', '--namespace', 'cli-branch',
            '--metadata', 'cli_branch.models:metadata', '--code-repository-root', str(tmp_path)]
    refused = CliRunner().invoke(app, [*base, '--module', 'cli_refused.migrations', '--branch-access', 'orders=owner'])
    assert refused.exit_code != 0 and 'never owner' in refused.output
    assert not (tmp_path / 'src/cli_refused').exists()
    result = CliRunner().invoke(app, [*base, '--module', 'cli_branch.migrations',
                                      '--branch-access', 'Orders=editor', '--branch-access', 'reporting=data_viewer'])
    assert result.exit_code == 0, result.output
    assert "branch_access={'orders': 'editor', 'reporting': 'data_viewer'}," in (
        tmp_path / 'src/cli_branch/migrations/__init__.py').read_text()
