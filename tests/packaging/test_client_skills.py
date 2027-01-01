"""`copy-metatables-skills` hands the packaged skills to the SDK copier, offline.

How the SDK copies (namespace replacement, stale removal, PINNED_FROM.txt) is
tested by the SDK; these tests cover only what MetaTables passes to it.
"""

from __future__ import annotations

import importlib
import json
import re
from importlib.metadata import version
from pathlib import Path

import pytest
from typer.testing import CliRunner

from metatables.cli.app import app
from metatables.cli.skills import SKILLS_PATH

PROJECT = Path(__file__).resolve().parents[2]
SKILLS = {
    "metatables-concept-names",
    "metatables-hosted-requests",
    "metatables-local-development",
    "metatables-meta-tables",
    "metatables-migrations",
    "metatables-table-discovery",
    "metatables-time-index-table-updates",
}
# Real applications and data vendors the skills have named before (#151, #209).
REAL_NAMES = re.compile(
    r"alpaca|binance|valmer|banxico|\bms[-_]markets|\bmsm_|mainsequence[-_. ]?(crm|erp|markets)", re.IGNORECASE)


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
    assert {entry["name"] for entry in payload["copied"]} == SKILLS
    assert not project.exists()


def test_copy_delivers_the_packaged_skills_unchanged(tmp_path):
    result = CliRunner().invoke(app, ["copy-metatables-skills", "--path", str(tmp_path)])
    assert result.exit_code == 0, result.output
    copied = tmp_path / ".agents/skills/metatables"
    delivered = {path.relative_to(copied): path.read_bytes() for path in copied.rglob("*") if path.is_file()}
    delivered.pop(Path("PINNED_FROM.txt"))
    assert delivered == {path.relative_to(SKILLS_PATH): path.read_bytes() for path in SKILLS_PATH.rglob("*.md")}
    assert {path.parts[0] for path in delivered} == SKILLS


def test_skills_name_no_real_application_or_vendor():
    """A project copies the skills into its own repository, and must not get other projects' names."""
    found = [f"{path.relative_to(SKILLS_PATH)}:{number}: {line.strip()}"
             for path in sorted(SKILLS_PATH.rglob("*.md"))
             for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
             if REAL_NAMES.search(line)]
    assert not found, "Use made-up names in examples, such as Acme and Globex:\n" + "\n".join(found)


@pytest.mark.parametrize("dry_run", [False, True])
def test_copy_refuses_source_checkout_even_when_target_is_nested(dry_run):
    command = ["--json", "copy-metatables-skills", "--path", str(PROJECT / "consumer")]
    if dry_run:
        command.append("--dry-run")
    result = CliRunner().invoke(app, command)
    assert result.exit_code == 2
    assert "inside a protected library source checkout" in json.loads(result.output)["error"]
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
    assert calls[0]["skills_path"] == SKILLS_PATH
    assert calls[0]["protected_code_repository_roots"] == (PROJECT,)
