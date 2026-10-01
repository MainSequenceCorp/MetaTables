"""Build portable client skill resources from the maintained repository sources."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from urllib.parse import unquote, urlsplit

SOURCE_SKILLS_PATH = Path(".agents/skills/client")
BUNDLED_SKILLS_PATH = "_client_skills"
_REFERENCE = re.compile(r"`((?:docs|src/metatables/examples|scripts)/[^`\n]+)`")
_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")


def build_client_skill_bundle(project: Path, destination: Path) -> list[Path]:
    """Stage client skills with snapshots of their referenced guides and examples.

    Guides retain their relative links: linked local documents are bundled too.
    This prepares package resources; copying to a consumer uses the SDK helper.
    """
    project = project.resolve()
    source = project / SOURCE_SKILLS_PATH
    skills = sorted(path for path in source.iterdir() if (path / "SKILL.md").is_file())
    if not skills:
        raise FileNotFoundError(f"No client skills found in {source}")
    outputs = []
    for skill in skills:
        target = destination / skill.name
        shutil.copytree(skill, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        pending = {project / name for name in _REFERENCE.findall((skill / "SKILL.md").read_text())}
        copied = set()
        while pending:
            reference = pending.pop().resolve()
            if reference in copied:
                continue
            if not reference.is_relative_to(project) or not reference.is_file():
                raise FileNotFoundError(f"Missing or external client skill reference: {reference}")
            copied.add(reference)
            resource = target / "references" / reference.relative_to(project)
            resource.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(reference, resource)
            if reference.suffix == ".md":
                for link in _LINK.findall(reference.read_text()):
                    url = urlsplit(link.strip("<>"))
                    if not url.scheme and not url.netloc and url.path:
                        pending.add(reference.parent / unquote(url.path))
        outputs.extend(path for path in target.rglob("*") if path.is_file())
    return sorted(outputs)
