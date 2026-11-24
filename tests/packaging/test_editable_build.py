"""Clean editable builds must work without pre-existing build directories."""

import shutil
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest

PROJECT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("kind", ["editable", "wheel"])
def test_clean_build_delivers_resources_only_for_installed_wheel(tmp_path, kind):
    for name in ("src/metatables/_build.py",):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PROJECT / name, target)
    sources = {
        "scripts/__init__.py": "",
        "src/metatables/__init__.py": "",
        ".mainsequence/workflows/metatables-api.yaml": "resources: []\n",
        "src/metatables/_client_skills/example/SKILL.md": "Example skill.\n",
        "pyproject.toml": '''[build-system]
requires = ["setuptools>=77"]
build-backend = "setuptools.build_meta"
[project]
name = "metatables-build-test"
version = "0.0.0"
[tool.setuptools.packages.find]
where = ["src"]
[tool.setuptools.package-data]
"metatables" = ["_client_skills/**/*.md"]
[tool.setuptools.cmdclass]
build_py = "metatables._build.BuildPy"
''',
    }
    for name, content in sources.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    if kind == "wheel":
        for name in ("api", "examples"):
            stale = tmp_path / "build/lib" / name
            stale.mkdir(parents=True)
            (stale / "__init__.py").write_text("OLD_PACKAGE = True\n")
        generated = tmp_path / "build/lib/metatables/_client_skills/example/references/docs/example.md"
        generated.parent.mkdir(parents=True)
        generated.write_text("Earlier generated reference.\n")
    result = subprocess.run(
        [sys.executable, "-c",
         f"import os; from setuptools.build_meta import build_{kind}; os.chdir({tmp_path.name!r}); build_{kind}('dist')"],
        cwd=tmp_path.parent, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    with ZipFile(next((tmp_path / "dist").glob("*.whl"))) as wheel:
        if kind == "wheel":
            assert not any(name.startswith(("api/", "examples/")) for name in wheel.namelist())
            assert wheel.read("metatables/_api_workflow.yaml") == b"resources: []\n"
            assert wheel.read("metatables/_client_skills/example/SKILL.md") == b"Example skill.\n"
            assert not any("/references/" in name for name in wheel.namelist())
        else:
            assert any(name.endswith(".pth") for name in wheel.namelist())
    assert not (tmp_path / "src/metatables/_api_workflow.yaml").exists()
    assert not (tmp_path / "src/metatables/_client_skills/example/references").exists()
