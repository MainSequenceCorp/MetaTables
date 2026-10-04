"""Client skill delivery must be offline, portable, and scoped to its namespace."""

from __future__ import annotations

import importlib
import json
import re
from importlib.metadata import version
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
from typer.testing import CliRunner

from metatables.cli.app import app

PROJECT = Path(__file__).resolve().parents[2]
SKILLS = {
    "metatables-local-development",
    "metatables-meta-tables",
    "metatables-migrations",
    "metatables-table-discovery",
    "metatables-time-index-table-updates",
    "metatables-upgrade-legacy-app",
}


@pytest.fixture(autouse=True)
def no_api_or_authentication(monkeypatch):
    cli = importlib.import_module("metatables.cli.app")
    monkeypatch.setattr(cli, "_client_transport", lambda: pytest.fail("Skill copying attempted API transport"))
    from mainsequence.cli import config
    monkeypatch.setattr(config, "get_tokens", lambda: pytest.fail("Skill copying requested login tokens"))
    import requests
    monkeypatch.setattr(requests.Session, "request", lambda *_args, **_kwargs: pytest.fail("Skill copying attempted HTTP"))


def test_dry_run_reports_version_and_destinations_without_creating_project(tmp_path):
    project = tmp_path / "consumer"
    result = CliRunner().invoke(app, ["--json", "copy-metatables-skills", "--path", str(project), "--dry-run"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["dry_run"] is True
    assert payload["pinned_version"] == version("mainsequence-metatable")
    assert payload["destination_root"] == str(project / ".agents/skills/metatables")
    assert {entry["name"] for entry in payload["updated"]} == SKILLS
    assert not project.exists()


def test_copy_and_refresh_replace_only_the_metatables_namespace_with_portable_references(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    unrelated = tmp_path / ".agents/skills/mainsequence/custom/SKILL.md"
    unrelated.parent.mkdir(parents=True)
    unrelated.write_text("consumer instructions")
    bundle = tmp_path / ".agents/skills/metatables"
    custom = bundle / "consumer-custom/SKILL.md"
    custom.parent.mkdir(parents=True)
    custom.write_text("custom")
    runner = CliRunner()
    first = runner.invoke(app, ["copy-metatables-skills"])
    assert first.exit_code == 0, first.output
    stale = bundle / "metatables-meta-tables/old.txt"
    stale.write_text("old instructions")
    second = runner.invoke(app, ["--json", "copy-metatables-skills"])
    assert second.exit_code == 0, second.output
    assert not stale.exists()
    assert unrelated.read_text() == "consumer instructions"
    # The SDK owns the whole namespace: folders the client does not ship are removed.
    assert not custom.parent.exists()
    pin = (bundle / "PINNED_FROM.txt").read_text()
    assert f"pinned_version={version('mainsequence-metatable')}" in pin
    assert "library_name=mainsequence-metatable" in pin
    assert "command=metatables copy-metatables-skills" in pin
    for name in SKILLS:
        skill = bundle / name
        instructions = (skill / "SKILL.md").read_text()
        for reference in re.findall(r"`((?:docs|src/metatables/examples|scripts)/[^`\n]+)`", instructions):
            assert (skill / "references" / reference).is_file(), reference
        for path in skill.rglob("*.md"):
            for reference in re.findall(r"\[[^\]]*\]\(([^)\s]+)\)", path.read_text()):
                url = urlsplit(reference.strip("<>"))
                if not url.scheme and not url.netloc and url.path:
                    assert (path.parent / unquote(url.path)).is_file(), (path, reference)


@pytest.mark.parametrize("dry_run", [False, True])
def test_copy_refuses_source_checkout_even_when_target_is_nested(dry_run):
    command = ["--json", "copy-metatables-skills", "--path", str(PROJECT / "consumer")]
    if dry_run:
        command.append("--dry-run")
    result = CliRunner().invoke(app, command)
    assert result.exit_code == 2
    assert "outside the MetaTables source checkout" in json.loads(result.output)["error"]
    assert not (PROJECT / "consumer").exists()


def test_sdk_helper_performs_the_copy(tmp_path, monkeypatch):
    from mainsequence import scaffold_skills
    original = scaffold_skills.copy_scaffold_skills
    calls = []

    def tracked(**kwargs):
        calls.append(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(scaffold_skills, "copy_scaffold_skills", tracked)
    result = CliRunner().invoke(app, ["copy-metatables-skills", "--path", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert calls[0]["namespace"] == "metatables"
    assert calls[0]["library_name"] == "mainsequence-metatable"


def test_missing_reference_blocks_the_entire_bundle_before_consumer_writes(tmp_path, monkeypatch):
    from metatables.cli import skills
    source = tmp_path / "source"
    skill = source / ".agents/skills/client/broken"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("Read `docs/missing.md`.")
    monkeypatch.setattr(skills, "source_checkout_root", lambda: source)
    target = tmp_path / "consumer"
    result = CliRunner().invoke(app, ["copy-metatables-skills", "--path", str(target)])
    assert result.exit_code == 2
    assert "Missing or external client skill reference" in result.output
    assert not target.exists()
