"""Main Sequence Job: check, build and publish mainsequence-metatable after the API rolls out.

The branch selects the channel. `development` publishes X.Y.Z.devN; `main`
publishes X.Y.Z, then creates its GitHub release and declares the next version
on `development`. Other branches publish nothing.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHANNELS = {"development": "development", "main": "stable"}
PYPI_TOKEN_SECRET = "METATABLES_PYPI_TOKEN"
GITHUB_TOKEN_SECRET = "METATABLES_GITHUB_TOKEN"
UV = "uv==0.10.4"


def run(*args: str, env: dict[str, str] | None = None) -> None:
    print("+", " ".join(args), flush=True)
    subprocess.run(args, cwd=ROOT, env=env, check=True)


def capture(*args: str) -> str:
    print("+", " ".join(args), flush=True)
    return subprocess.run(args, cwd=ROOT, check=True, stdout=subprocess.PIPE, text=True).stdout.strip()


def secret(name: str) -> str:
    from mainsequence.client import Secret

    value = Secret.get(name=name, timeout=15).value
    if value is None:
        raise RuntimeError(f"Main Sequence Secret {name} has no value.")
    return value.get_secret_value()


def main() -> int:
    from mainsequence.code_repository_context import get_git_source_context

    source = get_git_source_context(code_repository_dir=ROOT)
    channel = CHANNELS.get(source.repository_branch)
    if channel is None:
        print(f"Branch {source.repository_branch!r} has no release channel; nothing to publish.")
        return 0
    # Read credentials before any work so a missing Secret fails fast.
    pypi_token = secret(PYPI_TOKEN_SECRET)
    github_token = secret(GITHUB_TOKEN_SECRET) if channel == "stable" else None

    uv = (sys.executable, "-m", "uv")
    python = str(ROOT / ".venv/bin/python")
    run(sys.executable, "-m", "pip", "install", "--quiet", UV)
    run(*uv, "lock", "--check")
    run(*uv, "sync", "--frozen", "--all-extras")
    run(*uv, "run", "--frozen", "--all-extras", "ruff", "check", "--no-fix", ".")
    run(*uv, "run", "--frozen", "--all-extras", "mkdocs", "build", "--strict")

    github_env = os.environ | {"GITHUB_TOKEN": github_token} if github_token else None
    if channel == "stable":
        version = capture(python, "scripts/dev_release_version.py", "--final")
        run(python, "-m", "scripts.github_release", "check-tag", version, source.commit_sha, env=github_env)
    else:
        # Invoke the venv interpreter directly after the temporary version edit:
        # uv sync/run would try to reconcile it with the stable lockfile.
        version = capture(python, "scripts/dev_release_version.py", "--next-dev", "--write")
    print(f"Publishing mainsequence-metatable {version} from {source.commit_sha} ({source.repository_branch}).", flush=True)

    shutil.rmtree(ROOT / "dist", ignore_errors=True)
    run(python, "-m", "build")
    run(python, "-m", "scripts.check_distribution_sources", "--expected-version", version)
    files = sorted(str(path) for path in (ROOT / "dist").iterdir())
    run(python, "-m", "twine", "check", "--strict", *files)
    for path in files:
        print(f"{Path(path).name} sha256={hashlib.sha256(Path(path).read_bytes()).hexdigest()}", flush=True)
    run(python, "-m", "twine", "upload", "--non-interactive", *files,
        env=os.environ | {"TWINE_USERNAME": "__token__", "TWINE_PASSWORD": pypi_token})

    if channel == "stable":
        run(python, "-m", "scripts.github_release", "publish", version, source.commit_sha, env=github_env)
    return 0


# A Job entrypoint runs on load, whichever way the platform launcher loads it.
raise SystemExit(main())
