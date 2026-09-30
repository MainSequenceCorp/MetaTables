"""Copy the installed client's skill bundle through the Main Sequence SDK."""

from __future__ import annotations

import tomllib
from contextlib import contextmanager
from importlib.metadata import version
from importlib.resources import as_file, files
from pathlib import Path
from tempfile import TemporaryDirectory

from metatables._skill_bundle import (
    BUNDLED_SKILLS_PATH,
    SOURCE_SKILLS_PATH,
    build_client_skill_bundle,
)

LIBRARY_NAME = "mainsequence-metatable"
SKILL_NAMESPACE = "metatables"
COPY_COMMAND = "metatables copy-metatables-skills"


def _is_source_checkout(path: Path) -> bool:
    configuration = path / "pyproject.toml"
    if not configuration.is_file() or not (path / "src/metatables").is_dir():
        return False
    try:
        return tomllib.loads(configuration.read_text()).get("project", {}).get("name") == LIBRARY_NAME
    except (OSError, ValueError):
        return False


def source_checkout_root() -> Path | None:
    root = Path(__file__).resolve().parents[3]
    return root if _is_source_checkout(root) else None


def _target_block_reason(path: Path) -> str | None:
    if any(_is_source_checkout(parent) for parent in (path, *path.parents)):
        return "Blocked: copy client skills into a consuming project, outside the MetaTables source checkout."
    return None


@contextmanager
def _client_skill_bundle():
    root = source_checkout_root()
    if root is not None:
        with TemporaryDirectory(prefix="metatables-client-skills-") as temporary:
            bundle = Path(temporary)
            build_client_skill_bundle(root, bundle)
            yield bundle, SOURCE_SKILLS_PATH.as_posix()
    else:
        resource = files("metatables").joinpath(BUNDLED_SKILLS_PATH)
        if not resource.is_dir():
            raise FileNotFoundError("The installed MetaTables client skill bundle is missing. Reinstall the package.")
        with as_file(resource) as bundle:
            yield bundle, f"metatables/{BUNDLED_SKILLS_PATH}"


def copy_client_skills(path: Path, *, dry_run: bool = False) -> dict:
    """Copy only client skills; no API transport, authentication or import side effects."""
    from mainsequence.scaffold_skills import copy_scaffold_skills

    with _client_skill_bundle() as (bundle, source_label):
        result = copy_scaffold_skills(
            code_repository_dir=path,
            library_name=LIBRARY_NAME,
            namespace=SKILL_NAMESPACE,
            skills_path=bundle,
            pinned_version=version(LIBRARY_NAME),
            command=COPY_COMMAND,
            dry_run=dry_run,
            code_repository_guard=_target_block_reason,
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
