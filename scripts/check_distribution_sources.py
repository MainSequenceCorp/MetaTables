"""Reject generated distributions containing deleted Python modules."""

from __future__ import annotations

import sys
import tarfile
from pathlib import Path
from zipfile import ZipFile


def check() -> list[str]:
    project = Path(__file__).resolve().parents[1]
    dist = project / "dist"
    wheels = sorted(dist.glob("metatables-*.whl"))
    sources = sorted(dist.glob("metatables-*.tar.gz"))
    if len(wheels) != 1 or len(sources) != 1:
        return ["Build exactly one wheel and one sdist before checking package sources."]

    api_expected = {
        str(path.relative_to(project))
        for path in (project / "api").rglob("*.py")
    }
    client_sources = tuple((project / "src/metatables").rglob("*.py"))
    wheel_expected = api_expected | {
        str(path.relative_to(project / "src")) for path in client_sources
    }
    sdist_expected = api_expected | {
        str(path.relative_to(project)) for path in client_sources
    }
    with ZipFile(wheels[0]) as archive:
        wheel_files = set(archive.namelist())
        wheel_modules = {
            name
            for name in archive.namelist()
            if name.startswith(("api/", "metatables/")) and name.endswith(".py")
        }
    with tarfile.open(sources[0], "r:gz") as archive:
        sdist_files = {m.name.split("/", 1)[1] for m in archive.getmembers() if m.isfile() and "/" in m.name}
        sdist_modules = {
            name.split("/", 1)[1]
            for member in archive.getmembers()
            if (name := member.name).count("/") >= 1
            and name.split("/", 1)[1].startswith(("api/", "src/metatables/"))
            and name.endswith(".py")
        }
    errors = []
    for resource in (
        "api/backend/migrations/script.py.mako",
        "metatables/migrations/templates/env.py.mako",
        "metatables/migrations/templates/script.py.mako",
    ):
        if resource not in wheel_files:
            errors.append(f"wheel omits migration resource: {resource}")
    for root in ("docs", "examples", "scripts", "tests", ".agents/skills"):
        for path in (project / root).rglob("*"):
            if path.is_file() and path.suffix in {".md", ".json", ".py", ".csv", ".mako"}:
                name = path.relative_to(project).as_posix()
                if name not in sdist_files:
                    errors.append(f"sdist omits verification/documentation source: {name}")
    for kind, actual, expected in (
        ("wheel", wheel_modules, wheel_expected),
        ("sdist", sdist_modules, sdist_expected),
    ):
        for name in sorted(actual - expected):
            errors.append(f"{kind} contains deleted source module: {name}")
        for name in sorted(expected - actual):
            errors.append(f"{kind} omits source module: {name}")
    return errors


if __name__ == "__main__":
    problems = check()
    if problems:
        print("\n".join(problems), file=sys.stderr)
        raise SystemExit(1)
    print("Wheel and sdist Python modules match current source.")
