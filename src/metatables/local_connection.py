"""Private, process-lived connection to the laptop's one local API."""

import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import psutil

from metatables.local_files import local_storage_root, write_private_json


def server_file() -> Path:
    """Every checkout connects to the local API through this one file."""
    return local_storage_root() / "server.json"


def publish_development_client(path: Path, *, port: int, token: str, admin_port: int | None = None) -> str:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    launch_id = str(uuid4())
    write_private_json(path, {
        "api_url": f"http://127.0.0.1:{port}", "token": token, "admin_port": admin_port,
        "pid": os.getpid(), "process_created": psutil.Process().create_time(),
        "launch_id": launch_id,
    })
    return launch_id


def clear_development_client(path: Path, launch_id: str) -> None:
    try:
        values = json.loads(path.read_text())
        if isinstance(values, dict) and values.get("launch_id") == launch_id:
            path.unlink()
    except (OSError, ValueError):
        pass


def read_development_client(path: Path) -> dict:
    """Load only the launcher transport, before importing the SDK or examples."""
    try:
        if path.is_symlink() or path.stat().st_mode & 0o077 or path.stat().st_uid != os.getuid():
            raise ValueError("Private connection file must be owned by you with mode 0600.")
        values = json.loads(path.read_text())
        if not isinstance(values, dict):
            raise ValueError("Invalid developer connection information.")
        target = urlsplit(values["api_url"])
        if target.scheme != "http" or target.hostname != "127.0.0.1" or not target.port or target.path or target.query or target.fragment or target.username:
            raise ValueError("Invalid developer API address.")
        token, pid = values["token"], values["pid"]
        if not isinstance(token, str) or len(token) < 32 or type(pid) is not int or pid <= 0:
            raise ValueError("Invalid developer connection information.")
        if not token.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in token):
            raise ValueError("Invalid token.")
        if psutil.Process(pid).create_time() != values["process_created"]:
            raise ValueError("Stale launcher identity.")
    except (OSError, KeyError, TypeError, ValueError, psutil.Error) as exc:
        raise RuntimeError(
            "No running local MetaTables API. Start or restart 'metatables serve --local' from any project first."
        ) from exc
    return values


def running_server(path: Path | None = None) -> dict | None:
    """The live local API's connection, or None when no launcher is running."""
    try:
        return read_development_client(path or server_file())
    except RuntimeError:
        return None


def configure_development_client(path: Path) -> str:
    values = read_development_client(path)
    token = values["token"]
    os.environ["METATABLES_API_URL"] = values["api_url"]
    os.environ["METATABLES_LOCAL_TOKEN"] = token
    return values["api_url"]


def project_root(path: Path | None = None) -> Path:
    """Resolve the consuming Git checkout without platform registration."""
    import subprocess

    result = subprocess.run(["git", "-C", str(path or Path.cwd()), "rev-parse", "--show-toplevel"],
                            capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError("Run this command inside your application's Git checkout.")
    return Path(result.stdout.strip()).resolve()


def configure_local_client() -> str:
    """Select the laptop's running local API for the current Python process.

    Every checkout shares one local API and runtime. Call before importing client
    models. SDK platform authentication is unchanged. A missing or stale
    connection fails locally and never invokes hosted discovery.
    """
    return configure_development_client(server_file())
