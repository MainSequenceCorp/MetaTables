"""Copy the installed client's packaged skills through the Main Sequence SDK."""

from __future__ import annotations

import tomllib
from contextlib import contextmanager
from importlib.metadata import version
from importlib.resources import as_file, files
from pathlib import Path

LIBRARY_NAME = "mainsequence-metatable"
SKILL_NAMESPACE = "metatables"
COPY_COMMAND = "metatables copy-metatables-skills"
# Package data, like the SDK's `agent_scaffold/skills`; copied as-is.
SKILLS_RESOURCE = "_client_skills"


def source_checkout_root() -> Path | None:
    """The MetaTables checkout this code runs from, or None for an installed wheel."""
    root = Path(__file__).resolve().parents[3]
    try:
        name = tomllib.loads((root / "pyproject.toml").read_text()).get("project", {}).get("name")
    except (OSError, ValueError):
        return None
    return root if name == LIBRARY_NAME else None


@contextmanager
def _packaged_client_skills():
    resource = files("metatables").joinpath(SKILLS_RESOURCE)
    if not resource.is_dir():
        raise FileNotFoundError("The installed MetaTables client skills are missing. Reinstall the package.")
    with as_file(resource) as bundle:
        yield bundle, f"metatables/{SKILLS_RESOURCE}"


def copy_client_skills(path: Path, *, dry_run: bool = False) -> dict:
    """Copy only client skills; no API transport, authentication or import side effects."""
    from mainsequence.scaffold_skills import copy_scaffold_skills

    with _packaged_client_skills() as (bundle, source_label):
        result = copy_scaffold_skills(
            code_repository_dir=path,
            library_name=LIBRARY_NAME,
            namespace=SKILL_NAMESPACE,
            skills_path=bundle,
            pinned_version=version(LIBRARY_NAME),
            command=COPY_COMMAND,
            dry_run=dry_run,
            protected_code_repository_roots=tuple(filter(None, [source_checkout_root()])),
        )
        updated = [
            {"name": item.name, "source": f"{source_label}/{item.name}", "destination": str(item.destination)}
            for item in result.copied
        ]
        return {
            "code_repository": str(result.code_repository_dir),
            "source": source_label,
            "destination_root": str(result.destination_root),
            "library_name": result.library_name,
            "namespace": result.namespace,
            "pinned_version": result.pinned_version,
            "sentinel_path": str(result.sentinel_path),
            "dry_run": result.dry_run,
            "updated_count": len(updated),
            "updated": updated,
        }
