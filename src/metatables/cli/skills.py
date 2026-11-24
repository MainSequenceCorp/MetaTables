"""MetaTables' packaged client skills, copied by the SDK's `copy_scaffold_skills`."""

from __future__ import annotations

import tomllib
from importlib.metadata import version
from pathlib import Path

LIBRARY_NAME = "mainsequence-metatable"
SKILLS_PATH = Path(__file__).resolve().parents[1] / "_client_skills"


def source_checkout_root() -> Path | None:
    """The MetaTables checkout this code runs from, or None for an installed wheel."""
    root = Path(__file__).resolve().parents[3]
    try:
        name = tomllib.loads((root / "pyproject.toml").read_text()).get("project", {}).get("name")
    except (OSError, ValueError):
        return None
    return root if name == LIBRARY_NAME else None


def copy_client_skills(path: Path, *, dry_run: bool = False):
    from mainsequence.scaffold_skills import copy_scaffold_skills

    root = source_checkout_root()
    return copy_scaffold_skills(
        code_repository_dir=path,
        library_name=LIBRARY_NAME,
        namespace="metatables",
        skills_path=SKILLS_PATH,
        pinned_version=version(LIBRARY_NAME),
        command="metatables copy-metatables-skills",
        dry_run=dry_run,
        protected_code_repository_roots=(root,) if root else (),
    )
