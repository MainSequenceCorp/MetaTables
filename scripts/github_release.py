"""GitHub follow-up for a stable release, run by the release Job with GITHUB_TOKEN.

`check-tag` refuses a release tag on another commit before upload. `publish`
creates the GitHub release (which triggers the documentation workflow), merges
the released commit into `development` and declares the next patch there. Each
step is idempotent; `development` only moves by fast-forward, never overwritten.
"""

from __future__ import annotations

import argparse
import os
import re
import tomllib

import httpx
from packaging.version import Version

from scripts.dev_release_version import apply_version, next_patch

REPOSITORY = "mainsequence-projects/MetaTables"
DEVELOPMENT = "development"


class ReleaseError(RuntimeError):
    """A GitHub follow-up step cannot complete safely."""


def client() -> httpx.Client:
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        raise ReleaseError("GITHUB_TOKEN is required.")
    return httpx.Client(base_url=f"https://api.github.com/repos/{REPOSITORY}", timeout=30, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28"})


def checked(response: httpx.Response, action: str) -> httpx.Response:
    if response.is_success:
        return response
    raise ReleaseError(f"{action} failed: HTTP {response.status_code} {response.text[:300]}")


def tagged_commit(github: httpx.Client, tag: str) -> str | None:
    response = github.get(f"/git/ref/tags/{tag}")
    if response.status_code == 404:
        return None
    target = checked(response, f"Reading tag {tag}").json()["object"]
    if target["type"] == "tag":
        target = checked(github.get(f"/git/tags/{target['sha']}"), f"Reading tag {tag}").json()["object"]
    return target["sha"]


def check_tag(github: httpx.Client, version: str, commit: str) -> None:
    tagged = tagged_commit(github, f"v{version}")
    if tagged is not None and tagged != commit:
        raise ReleaseError(f"Tag v{version} points at another commit: {tagged}.")


def create_release(github: httpx.Client, version: str, commit: str) -> None:
    tag = f"v{version}"
    existing = github.get(f"/releases/tags/{tag}")
    if existing.status_code != 404:
        checked(existing, f"Reading release {tag}")
        print(f"Release {tag} already exists.")
        return
    checked(github.post("/releases", json={"tag_name": tag, "target_commitish": commit, "name": tag,
                                           "generate_release_notes": True}), f"Creating release {tag}")
    print(f"Created release {tag} at {commit}.")


def file_at(github: httpx.Client, path: str, ref: str) -> str:
    response = github.get(f"/contents/{path}", params={"ref": ref},
                          headers={"Accept": "application/vnd.github.raw+json"})
    return checked(response, f"Reading {path}").text


def lock_version(text: str, released: str, following: str) -> str:
    """Change only the root project's version, as `uv lock` does after a version bump."""
    pattern = re.compile(r'(\[\[package\]\]\nname = "mainsequence-metatable"\nversion = ")'
                         + re.escape(released) + r'"')
    updated, count = pattern.subn(rf'\g<1>{following}"', text)
    if count != 1:
        raise ReleaseError("uv.lock must declare the released project version exactly once.")
    return updated


def prepare_next_version(github: httpx.Client, released: str, commit: str) -> None:
    merge = github.post("/merges", json={"base": DEVELOPMENT, "head": commit,
                                         "commit_message": f"Merge release {released} into {DEVELOPMENT}"})
    checked(merge, f"Merging {commit} into {DEVELOPMENT}")
    head = checked(github.get(f"/git/ref/heads/{DEVELOPMENT}"), f"Reading {DEVELOPMENT}").json()["object"]["sha"]
    files = {path: file_at(github, path, head) for path in ("pyproject.toml", "uv.lock")}
    declared = tomllib.loads(files["pyproject.toml"])["project"]["version"]
    if declared != released:
        print(f"{DEVELOPMENT} already declares {declared}.")
        return
    following = next_patch(Version(released))
    files["pyproject.toml"] = apply_version(files["pyproject.toml"], following)
    files["uv.lock"] = lock_version(files["uv.lock"], released, following)
    base = checked(github.get(f"/git/commits/{head}"), "Reading the development commit").json()["tree"]["sha"]
    tree = checked(github.post("/git/trees", json={"base_tree": base, "tree": [
        {"path": path, "mode": "100644", "type": "blob", "content": text} for path, text in files.items()]}),
        "Writing the next-version tree").json()["sha"]
    bump = checked(github.post("/git/commits", json={
        "message": f"Declare {following} as the next release after {released}", "tree": tree, "parents": [head]}),
        "Writing the next-version commit").json()["sha"]
    # force=false: a concurrent push to development fails this step instead of being overwritten.
    checked(github.patch(f"/git/refs/heads/{DEVELOPMENT}", json={"sha": bump, "force": False}),
            f"Updating {DEVELOPMENT}")
    print(f"{DEVELOPMENT} declares {following}.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=["check-tag", "publish"])
    parser.add_argument("version")
    parser.add_argument("commit")
    args = parser.parse_args(argv)
    with client() as github:
        if args.step == "check-tag":
            check_tag(github, args.version, args.commit)
        else:
            create_release(github, args.version, args.commit)
            prepare_next_version(github, args.version, args.commit)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ReleaseError as error:
        print(f"error: {error}")
        raise SystemExit(1) from error
