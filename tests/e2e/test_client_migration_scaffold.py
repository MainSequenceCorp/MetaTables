"""Client-side Alembic scaffold uses the extracted package paths."""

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
    assert "mainsequence.meta_tables" not in package_init
    env = (first.root / "env.py").read_text()
    assert "from metatables.migrations.env import run_mainsequence_alembic_env" in env
    assert "example.migrations" in env
    assert (first.root / "script.py.mako").is_file()
    assert (first.root / "versions/daily_prices/__init__.py").is_file()
    second = scaffold_migration_package(**kwargs)
    assert {entry.action for entry in second.files} == {"skipped"}
