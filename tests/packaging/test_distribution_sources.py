"""A renamed or incomplete build must never pass the upload gate."""

import io
import tarfile
from zipfile import ZipFile

import pytest

from scripts.check_distribution_sources import check


def _distributions(project, *, metadata_name="mainsequence-metatable", metadata_version="0.1.0", omit=None, stale=False, license_expression="MIT", artifact_license="License terms", license_file_metadata=True):
    (project / "pyproject.toml").write_text('[project]\nname = "mainsequence-metatable"\nversion = "0.1.0"\nlicense = "MIT"\nlicense-files = ["LICENSE"]\n')
    sources = {
        "src/metatables/api/__init__.py": "",
        "src/metatables/__init__.py": "",
        "src/metatables/_admin_source.json": '{"repository":"fixture/admin","revision":"pinned","tree_sha256":"fixture"}\n',
        "src/metatables/api/backend/migrations/script.py.mako": "template",
        "src/metatables/migrations/templates/env.py.mako": "template",
        "src/metatables/migrations/templates/script.py.mako": "template",
        "docs/example.md": "example",
        ".agents/skills/client/metatables-test/SKILL.md": "Read `docs/example.md`.",
        ".mainsequence/workflows/metatables-api.yaml": "resources: []\n",
        "src/metatables/api/metatables/configuration.yaml": "local_mode_available: false\n",
        "uv.lock": "version = 1",
        "LICENSE": "License terms",
    }
    for name, text in sources.items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    dist = project / "dist"
    dist.mkdir()
    headers = f"Name: {metadata_name}\nVersion: {metadata_version}\nLicense-Expression: {license_expression}\n".encode()
    if license_file_metadata:
        headers += b"License-File: LICENSE\n"
    with ZipFile(dist / "mainsequence_metatable-0.1.0-py3-none-any.whl", "w") as archive:
        for name, text in sources.items():
            if name.startswith("src/metatables/") and name != omit:
                archive.writestr(name.removeprefix("src/"), text)
        for name, source in {
            "metatables/_api_workflow.yaml": ".mainsequence/workflows/metatables-api.yaml",
            "metatables/_client_skills/metatables-test/SKILL.md": ".agents/skills/client/metatables-test/SKILL.md",
            "metatables/_client_skills/metatables-test/references/docs/example.md": "docs/example.md",
        }.items():
            if name != omit:
                archive.writestr(name, sources[source])
        archive.writestr("mainsequence_metatable-0.1.0.dist-info/METADATA", headers)
        if omit != "LICENSE":
            archive.writestr("mainsequence_metatable-0.1.0.dist-info/licenses/LICENSE", artifact_license)
        if stale:
            archive.writestr("metatables/deleted.py", "")
    with tarfile.open(dist / "mainsequence_metatable-0.1.0.tar.gz", "w:gz") as archive:
        for name in [*sources, "pyproject.toml", "PKG-INFO"]:
            if name == omit:
                continue
            payload = headers if name == "PKG-INFO" else (project / name).read_bytes()
            if name == "LICENSE":
                payload = artifact_license.encode()
            member = tarfile.TarInfo(f"mainsequence_metatable-0.1.0/{name}")
            member.size = len(payload)
            archive.addfile(member, io.BytesIO(payload))
    return dist


def test_distribution_name_does_not_rename_python_packages(tmp_path):
    _distributions(tmp_path)
    assert check(tmp_path) == []


@pytest.mark.parametrize("override", [{"metadata_name": "metatables"}, {"metadata_version": "0.0.9"}])
def test_wrong_metadata_is_refused(tmp_path, override):
    _distributions(tmp_path, **override)
    assert any("metadata" in error for error in check(tmp_path))


def test_expected_development_version_checks_both_artifacts(tmp_path):
    _distributions(tmp_path)
    errors = check(tmp_path, expected_version="0.1.0.dev8")
    assert any("wheel: metadata" in error for error in errors)
    assert any("sdist: metadata" in error for error in errors)


@pytest.mark.parametrize("omit", ["src/metatables/__init__.py", "src/metatables/api/backend/migrations/script.py.mako", "docs/example.md", "uv.lock"])
def test_missing_sources_resources_and_lockfile_are_refused(tmp_path, omit):
    _distributions(tmp_path, omit=omit)
    assert any("omits" in error for error in check(tmp_path))


def test_deleted_module_is_refused(tmp_path):
    _distributions(tmp_path, stale=True)
    assert any("deleted source module" in error for error in check(tmp_path))


@pytest.mark.parametrize("name", ["api/__init__.py", "examples/__init__.py", "api.py", "examples.py"])
def test_generic_top_level_modules_are_refused(tmp_path, name):
    dist = _distributions(tmp_path)
    wheel = next(dist.glob("*.whl"))
    with ZipFile(wheel, "a") as archive:
        archive.writestr(name, "")
    assert f"wheel installs a file outside the MetaTables namespace: {name}" in check(tmp_path)


def test_top_level_metadata_cannot_claim_consumer_packages(tmp_path):
    dist = _distributions(tmp_path)
    with ZipFile(next(dist.glob("*.whl")), "a") as archive:
        archive.writestr("mainsequence_metatable-0.1.0.dist-info/top_level.txt", "api\nexamples\nmetatables\n")
    assert "wheel must declare only the metatables top-level package" in check(tmp_path)


@pytest.mark.parametrize("resource", [
    "metatables/_client_skills/metatables-test/SKILL.md",
    "metatables/_client_skills/metatables-test/references/docs/example.md",
])
def test_missing_client_skill_resources_are_refused(tmp_path, resource):
    _distributions(tmp_path, omit=resource)
    assert f"wheel omits client skill resource: {resource}" in check(tmp_path)


def test_missing_license_text_is_refused_in_both_distributions(tmp_path):
    _distributions(tmp_path, omit="LICENSE")
    errors = check(tmp_path)
    assert "wheel omits license file: LICENSE" in errors
    assert "sdist omits license file: LICENSE" in errors


def test_changed_license_text_is_refused_in_both_distributions(tmp_path):
    _distributions(tmp_path, artifact_license="Other license terms")
    errors = check(tmp_path)
    assert "wheel changes license text: LICENSE" in errors
    assert "sdist changes license text: LICENSE" in errors


@pytest.mark.parametrize("override, message", [
    ({"license_expression": "Apache-2.0"}, "metadata has an unexpected license expression"),
    ({"license_file_metadata": False}, "metadata omits license file: LICENSE"),
])
def test_license_metadata_is_required_in_both_distributions(tmp_path, override, message):
    _distributions(tmp_path, **override)
    errors = check(tmp_path)
    assert f"wheel: {message}" in errors
    assert f"sdist: {message}" in errors


def test_leftover_distributions_are_refused(tmp_path):
    dist = _distributions(tmp_path)
    (dist / "metatables-0.0.1-py3-none-any.whl").touch()
    assert check(tmp_path) == ["Build exactly one wheel and one sdist before checking package sources."]
