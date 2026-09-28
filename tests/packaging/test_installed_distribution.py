"""Run these tests from outside the checkout to validate the installed wheel."""

from importlib.resources import files
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect
from typer.testing import CliRunner


def test_required_published_sdk_interfaces():
    from metatables.sdk_compat import require_sdk_capabilities

    require_sdk_capabilities(server=True)


def test_public_packages_and_cli_import_without_credentials():
    import api
    import metatables
    from metatables.cli.app import app

    assert api.__file__ and metatables.__file__
    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0, result.output
    assert "serve" in result.output


def test_migration_templates_are_installed():
    for resource in ("env.py.mako", "script.py.mako"):
        assert files("metatables.migrations.templates").joinpath(resource).is_file()
    assert files("api.backend.migrations").joinpath("script.py.mako").is_file()


def test_catalog_migrates_without_repository_configuration(tmp_path, monkeypatch):
    from api.backend.persistence.models import Base

    url = f"sqlite:///{tmp_path / 'catalog.sqlite'}"
    monkeypatch.setenv("METATABLES_CATALOG_DATABASE_URL", url)
    config = Config()
    config.set_main_option("script_location", str(files("api.backend.migrations")))
    command.upgrade(config, "head")
    engine = create_engine(url)
    try:
        assert set(Base.metadata.tables) <= set(inspect(engine).get_table_names())
    finally:
        engine.dispose()
    command.check(config)


def test_clean_wheel_run_does_not_import_checkout_sources():
    import os

    import api
    import metatables

    # The CI smoke invocation supplies this only in its new wheel environment.
    checkout = os.environ.get("METATABLES_SOURCE_CHECKOUT")
    if checkout:
        for module in (api, metatables):
            assert not Path(module.__file__).resolve().is_relative_to(Path(checkout).resolve())
