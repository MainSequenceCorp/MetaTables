"""Verify distribution identity, version, and complete current package sources."""

from __future__ import annotations

import argparse
import sys
import tarfile
import tomllib
from email.parser import BytesParser
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from packaging.utils import canonicalize_name, parse_sdist_filename, parse_wheel_filename
from packaging.version import Version

from metatables._skill_bundle import build_client_skill_bundle

PROJECT = Path(__file__).resolve().parents[1]


def check(project: Path = PROJECT, *, dist: Path | None = None, expected_version: str | None = None) -> list[str]:
    dist = dist or project / "dist"
    metadata = tomllib.loads((project / "pyproject.toml").read_text())["project"]
    expected_name = canonicalize_name(metadata["name"])
    expected_version = expected_version or metadata["version"]
    license_sources = {
        path.relative_to(project).as_posix(): path.read_bytes()
        for pattern in metadata.get("license-files", [])
        for path in project.glob(pattern)
        if path.is_file()
    }
    wheels = sorted(dist.glob("*.whl"))
    sources = sorted(dist.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sources) != 1:
        return ["Build exactly one wheel and one sdist before checking package sources."]

    errors = []
    for path, parser in ((wheels[0], parse_wheel_filename), (sources[0], parse_sdist_filename)):
        try:
            name, version, *_ = parser(path.name)
            if name != expected_name or version != Version(expected_version):
                errors.append(f"{path.name}: filename does not identify {expected_name} {expected_version}")
        except ValueError as exc:
            errors.append(f"{path.name}: invalid distribution filename: {exc}")

    def check_metadata(kind: str, payload: bytes) -> None:
        headers = BytesParser().parsebytes(payload)
        if canonicalize_name(headers.get("Name", "")) != expected_name:
            errors.append(f"{kind}: metadata has an unexpected distribution name")
        try:
            if Version(headers.get("Version", "")) != Version(expected_version):
                errors.append(f"{kind}: metadata does not declare expected version {expected_version}")
        except ValueError:
            errors.append(f"{kind}: metadata has no valid version")
        if isinstance(metadata.get("license"), str) and headers.get("License-Expression") != metadata["license"]:
            errors.append(f"{kind}: metadata has an unexpected license expression")
        for name in license_sources:
            if name not in headers.get_all("License-File", []):
                errors.append(f"{kind}: metadata omits license file: {name}")

    package_sources = tuple((project / "src/metatables").rglob("*.py"))
    wheel_expected = {path.relative_to(project / "src").as_posix() for path in package_sources}
    sdist_expected = {path.relative_to(project).as_posix() for path in package_sources}
    workflow_path = ".mainsequence/workflows/metatables-api.yaml"
    workflow_source = (project / workflow_path).read_bytes()
    with ZipFile(wheels[0]) as archive:
        wheel_files = set(archive.namelist())
        for name in sorted(wheel_files):
            if not name.startswith("metatables/") and not name.split("/", 1)[0].endswith(".dist-info"):
                errors.append(f"wheel installs a file outside the MetaTables namespace: {name}")
            if name.endswith(".dist-info/top_level.txt"):
                if archive.read(name).decode().split() != ["metatables"]:
                    errors.append("wheel must declare only the metatables top-level package")
        admin_manifest = "metatables/_admin_source.json"
        if admin_manifest not in wheel_files or archive.read(admin_manifest) != (project / "src" / admin_manifest).read_bytes():
            errors.append("wheel must bundle the exact pinned Admin source manifest")
        bundled_workflow = "metatables/_api_workflow.yaml"
        if bundled_workflow not in wheel_files or archive.read(bundled_workflow) != workflow_source:
            errors.append("wheel must bundle the exact automatic API deployment workflow")
        with TemporaryDirectory(prefix="metatables-skill-check-") as temporary:
            bundle = Path(temporary)
            expected_skills = {
                "metatables/_client_skills/" + path.relative_to(bundle).as_posix(): path.read_bytes()
                for path in build_client_skill_bundle(project, bundle)
            }
        for name, payload in expected_skills.items():
            if name not in wheel_files:
                errors.append(f"wheel omits client skill resource: {name}")
            elif archive.read(name) != payload:
                errors.append(f"wheel changes client skill resource: {name}")
        for name in sorted(wheel_files - expected_skills.keys()):
            if name.startswith("metatables/_client_skills/"):
                errors.append(f"wheel contains deleted client skill resource: {name}")
        metadata_paths = [name for name in wheel_files if name.endswith(".dist-info/METADATA")]
        if len(metadata_paths) == 1:
            check_metadata("wheel", archive.read(metadata_paths[0]))
            license_root = metadata_paths[0].removesuffix("/METADATA") + "/licenses/"
            for name, payload in license_sources.items():
                if license_root + name not in wheel_files:
                    errors.append(f"wheel omits license file: {name}")
                elif archive.read(license_root + name) != payload:
                    errors.append(f"wheel changes license text: {name}")
        else:
            errors.append("wheel must contain exactly one distribution METADATA file")
        wheel_modules = {
            name
            for name in archive.namelist()
            if name.startswith("metatables/") and name.endswith(".py")
            and not name.startswith("metatables/_client_skills/")
        }
    with tarfile.open(sources[0], "r:gz") as archive:
        metadata_members = [member for member in archive.getmembers() if member.isfile() and member.name.count("/") == 1 and member.name.endswith("/PKG-INFO")]
        if len(metadata_members) == 1:
            stream = archive.extractfile(metadata_members[0])
            if stream is not None:
                check_metadata("sdist", stream.read())
        else:
            errors.append("sdist must contain exactly one top-level PKG-INFO file")
        sdist_files = {m.name.split("/", 1)[1] for m in archive.getmembers() if m.isfile() and "/" in m.name}
        for member in archive.getmembers():
            name = member.name.split("/", 1)[-1]
            if member.isfile() and name == workflow_path:
                stream = archive.extractfile(member)
                if stream is None or stream.read() != workflow_source:
                    errors.append("sdist changes the automatic API deployment workflow")
            if member.isfile() and name in license_sources:
                stream = archive.extractfile(member)
                if stream is not None and stream.read() != license_sources[name]:
                    errors.append(f"sdist changes license text: {name}")
        for name in license_sources:
            if name not in sdist_files:
                errors.append(f"sdist omits license file: {name}")
        if workflow_path not in sdist_files:
            errors.append("sdist omits the automatic API deployment workflow")
        sdist_modules = {
            name.split("/", 1)[1]
            for member in archive.getmembers()
            if (name := member.name).count("/") >= 1
            and name.split("/", 1)[1].startswith("src/metatables/")
            and name.endswith(".py")
        }
    for resource in (
        "metatables/api/backend/migrations/script.py.mako",
        "metatables/migrations/templates/env.py.mako",
        "metatables/migrations/templates/script.py.mako",
        "metatables/api/metatables/configuration.yaml",
    ):
        if resource not in wheel_files:
            errors.append(f"wheel omits migration resource: {resource}")
    for root in ("docs", "src/metatables/examples", "scripts", "tests", ".agents/skills"):
        for path in (project / root).rglob("*"):
            if path.is_file() and path.suffix in {".md", ".json", ".py", ".csv", ".mako"}:
                name = path.relative_to(project).as_posix()
                if name not in sdist_files:
                    errors.append(f"sdist omits verification/documentation source: {name}")
    for name in ("pyproject.toml", "README.md", "uv.lock", "LICENSE", "compose.database-tests.yml", "api/metatables/main.py",
                 "tests/database_backend/Dockerfile", "tests/database_backend/Dockerfile.dockerignore"):
        if (project / name).is_file() and name not in sdist_files:
            errors.append(f"sdist omits project metadata: {name}")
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist-dir", type=Path, help="Distribution directory; defaults to dist/.")
    parser.add_argument("--expected-version", help="Version computed by the publishing workflow.")
    args = parser.parse_args()
    problems = check(dist=args.dist_dir, expected_version=args.expected_version)
    if problems:
        print("\n".join(problems), file=sys.stderr)
        raise SystemExit(1)
    print("Wheel and sdist names, versions, resources, and sources passed.")
