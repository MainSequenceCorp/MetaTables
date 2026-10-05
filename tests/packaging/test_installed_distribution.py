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
    import metatables
    import metatables.api
    from metatables.cli.app import app

    assert metatables.api.__file__ and metatables.__file__
    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0, result.output
    assert "serve" in result.output


def test_server_and_cli_do_not_collide_with_consumer_packages(tmp_path):
    import os
    import subprocess
    import sys

    import metatables

    consumer = tmp_path / "consumer"
    for name in ("api", "examples"):
        package = consumer / name
        package.mkdir(parents=True)
        (package / "__init__.py").write_text('OWNER = "consumer"\n')
    other_directory = tmp_path / "outside"
    other_directory.mkdir()
    package_root = Path(metatables.__file__).resolve().parent.parent
    environment = {"PATH": os.environ["PATH"], "HOME": str(tmp_path),
                   "PYTHONPATH": os.pathsep.join((str(consumer), str(package_root)))}
    code = '''
import api, examples
from metatables.api.app.main import create_app
from metatables.api.app.runtime import RuntimeConfig
from metatables.api.metatables.main import app
from metatables.cli.app import app as cli
from typer.testing import CliRunner
assert api.OWNER == examples.OWNER == "consumer"
assert "/runtime-context/" in create_app(RuntimeConfig(local_mode=False)).openapi()["paths"]
assert "/runtime-context/" in app.openapi()["paths"]
result = CliRunner().invoke(cli, ["init", "--local"])
assert result.exit_code == 0, result.output
print("consumer packages, server imports and CLI initialization passed")
'''
    for directory in (consumer, other_directory):
        subprocess.run(["git", "init", "-q"], cwd=directory, check=True, capture_output=True)
        result = subprocess.run([sys.executable, "-c", code], cwd=directory,
                                env=environment, capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stdout + result.stderr


def test_distribution_owns_only_the_metatables_top_level_package():
    from importlib.metadata import distribution

    from metatables.cli.skills import source_checkout_root

    if source_checkout_root() is None:
        installed = distribution("mainsequence-metatable")
        assert installed.read_text("top_level.txt").split() == ["metatables"]
        assert not any(str(path).startswith(("api/", "examples/")) for path in installed.files)


def test_client_skills_copy_from_installed_bundle_outside_checkout(tmp_path, monkeypatch):
    import json
    from importlib.metadata import version

    import requests

    from metatables.cli.app import app
    from metatables.cli.skills import source_checkout_root

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(requests.Session, "request", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Skill copy attempted HTTP")))
    bundle = files("metatables").joinpath("_client_skills")
    # The regular source suite also runs this module; this gate applies to wheels.
    if source_checkout_root() is None:
        assert bundle.is_dir()
    result = CliRunner().invoke(app, ["--json", "copy-metatables-skills"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["updated_count"] == 6
    assert payload["pinned_version"] == version("mainsequence-metatable")
    if source_checkout_root() is None:
        assert payload["source"] == "metatables/_client_skills"
    installed = tmp_path / ".agents/skills/metatables"
    local = installed / "metatables-local-development"
    assert (local / "SKILL.md").is_file()
    assert (local / "references/docs/operations/local-runtime.md").is_file()
    assert (local / "references/src/metatables/examples/local_app/README.md").is_file()
    assert (installed / "metatables-meta-tables/SKILL.md").is_file()
    assert (installed / "metatables-meta-tables/references/src/metatables/examples/tables.py").is_file()
    assert (installed / "metatables-migrations/SKILL.md").is_file()
    assert (installed / "metatables-migrations/references/docs/client/define-and-migrate-tables.md").is_file()
    assert (installed / "metatables-table-discovery/SKILL.md").is_file()
    assert (installed / "metatables-table-discovery/references/docs/adr/api/0018-table-search.md").is_file()
    assert (installed / "metatables-time-index-table-updates/SKILL.md").is_file()
    assert (installed / "metatables-upgrade-legacy-app/SKILL.md").is_file()
    assert (installed / "metatables-upgrade-legacy-app/references/docs/client/upgrade-legacy-app.md").is_file()


def test_migration_templates_are_installed():
    for resource in ("env.py.mako", "script.py.mako"):
        assert files("metatables.migrations.templates").joinpath(resource).is_file()
    assert files("metatables.api.backend.migrations").joinpath("script.py.mako").is_file()


def test_api_deployment_name_is_readable_outside_the_checkout(tmp_path, monkeypatch):
    from metatables.endpoint import deployment_name

    expected = deployment_name()
    monkeypatch.chdir(tmp_path)
    assert deployment_name() == expected
    import os
    if os.environ.get("METATABLES_SOURCE_CHECKOUT"):
        import yaml
        workflow = yaml.safe_load(files("metatables").joinpath("_api_workflow.yaml").read_text())
        source_path = workflow['resources'][0]['spec']['source_path']
        assert Path(source_path).parent.name == expected
        deployment = yaml.safe_load(files('metatables.api.metatables').joinpath('configuration.yaml').read_text())
        assert deployment['local_mode_available'] is False
        assert 'application_migration_providers' not in deployment


def test_tutorial_provider_and_revision_are_installed():
    from alembic.script import ScriptDirectory

    from metatables.migrations import (
        alembic_config_for_provider,
        load_alembic_metatable_migration_provider,
    )

    provider = load_alembic_metatable_migration_provider('metatables.examples.tutorial.migrations:migration')
    config = alembic_config_for_provider(provider, sqlalchemy_url='sqlite://')
    assert ScriptDirectory.from_config(config).get_heads() == ['0002']
    assert files('metatables.examples.tutorial').joinpath('data/yahoo_spy_qqq_iwm_2026-06-15_2026-07-17.csv').is_file()


def test_catalog_migrates_without_repository_configuration(tmp_path):
    from metatables.api.backend.persistence.models import Base

    url = f"sqlite:///{tmp_path / 'catalog.sqlite'}"
    config = Config()
    config.set_main_option("sqlalchemy.url", url)
    config.set_main_option("script_location", str(files("metatables.api.backend.migrations")))
    command.upgrade(config, "head")
    engine = create_engine(url)
    try:
        assert set(Base.metadata.tables) <= set(inspect(engine).get_table_names())
    finally:
        engine.dispose()
    command.check(config)


def test_clean_wheel_run_does_not_import_checkout_sources():
    import os

    import metatables
    import metatables.api

    # The manual smoke invocation supplies this only in its new wheel environment.
    checkout = os.environ.get("METATABLES_SOURCE_CHECKOUT")
    if checkout:
        for module in (metatables.api, metatables):
            assert not Path(module.__file__).resolve().is_relative_to(Path(checkout).resolve())


def test_managed_admin_and_local_example_resources_are_installed():
    from alembic.script import ScriptDirectory

    from metatables.cli.admin_install import source_spec
    from metatables.migrations import (
        alembic_config_for_provider,
        load_alembic_metatable_migration_provider,
    )

    spec = source_spec()
    assert len(spec['revision']) == 40 and len(spec['tree_sha256']) == 64
    provider = load_alembic_metatable_migration_provider('metatables.examples.local_app.migrations:migration')
    assert ScriptDirectory.from_config(alembic_config_for_provider(provider, sqlalchemy_url='sqlite://')).get_heads() == ['0001']
    assert files('metatables.examples.local_app').joinpath('migrations/script.py.mako').is_file()
