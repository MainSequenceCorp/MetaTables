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
