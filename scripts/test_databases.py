"""Manually run the database matrix locally, with one isolated engine at a time."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
ENGINES = ("sqlite", "postgresql", "timescale_db", "mysql", "mssql")
SERVICES = {
    "postgresql": "postgresql",
    "timescale_db": "timescale",
    "mysql": "mysql",
    "mssql": "mssql",
}


def prepare_sdk(source=None):
    """Package only SDK source, never a checkout's credentials or local state."""
    from importlib.metadata import version

    import mainsequence

    destination = ROOT / ".local/database-tests/sdk"
    destination.mkdir(parents=True, exist_ok=True)
    source = Path(source) if source else Path(mainsequence.__file__).resolve().parent.parent
    requirement = f"mainsequence[server]=={version('mainsequence')}"
    if (source / "pyproject.toml").is_file():
        with TemporaryDirectory(prefix="metatables-test-sdk-") as directory:
            package = Path(directory)
            for name in ("pyproject.toml", "README.md", "LICENSE"):
                shutil.copyfile(source / name, package / name)
            for name in ("mainsequence", "agent_scaffold"):
                if (source / name).is_dir():
                    shutil.copytree(
                        source / name,
                        package / name,
                        ignore=shutil.ignore_patterns(
                            "__pycache__", "*.pyc", ".env", ".local", ".git"
                        ),
                    )
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "build",
                    "--wheel",
                    "--no-isolation",
                    "--outdir",
                    str(package / "wheels"),
                    str(package),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            wheels = list((package / "wheels").glob("*.whl"))
            if len(wheels) != 1:
                raise RuntimeError("Expected one SDK wheel")
            shutil.copyfile(wheels[0], destination / wheels[0].name)
            requirement = "/tmp/sdk/" + wheels[0].name
    (destination / "requirements.txt").write_text(requirement + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engines", nargs="+", choices=ENGINES, default=list(ENGINES))
    parser.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--sdk-source", type=Path)
    args = parser.parse_args()
    if args.inside:
        from metatables.sdk_compat import require_sdk_capabilities

        require_sdk_capabilities(server=True)
        result = 0
        for engine in args.engines:
            print(f"Testing database backend: {engine}", flush=True)
            code = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "tests/database_backend",
                    "-q",
                    "--tb=short",
                    "-p",
                    "no:cacheprovider",
                    f"--junitxml=/results/{engine}.xml",
                ],
                cwd=ROOT,
                env=dict(os.environ, METATABLES_TEST_ENGINE=engine),
            ).returncode
            result = result or code
        return result
    prepare_sdk(args.sdk_source)
    results = ROOT / ".local/database-tests/results"
    results.mkdir(parents=True, exist_ok=True)
    project = "metatables-tests-" + uuid4().hex[:12]
    compose = ["docker", "compose", "-p", project, "-f", str(ROOT / "compose.database-tests.yml")]
    try:
        subprocess.run([*compose, "build", "tests"], check=True, cwd=ROOT)
        result = 0
        for engine in args.engines:
            service = SERVICES.get(engine)
            print(f"Starting local database checks: {engine}", flush=True)
            try:
                if service:
                    subprocess.run(
                        [*compose, "up", "-d", "--wait", "--wait-timeout", "300", service],
                        check=True,
                        cwd=ROOT,
                    )
                code = subprocess.run(
                    [*compose, "run", "--rm", "--no-deps", "tests", "--engines", engine],
                    cwd=ROOT,
                ).returncode
                result = result or code
            finally:
                if service:
                    subprocess.run([*compose, "stop", service], check=True, cwd=ROOT)
        return result
    finally:
        with (results / (project + ".log")).open("w") as stream:
            subprocess.run(
                [*compose, "logs", "--no-color"], stdout=stream, stderr=subprocess.STDOUT, cwd=ROOT
            )
        subprocess.run([*compose, "down", "--volumes", "--remove-orphans"], check=True, cwd=ROOT)


if __name__ == "__main__":
    raise SystemExit(main())
