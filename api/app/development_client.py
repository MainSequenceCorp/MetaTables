"""Private, process-lived connection information for local example debugging."""

import json
import os
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

CLIENT_FILE = Path(".local/development-client.json")


def publish_development_client(project_dir: Path, *, port: int, token: str) -> str:
    path = project_dir / CLIENT_FILE
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    launch_id = str(uuid4())
    descriptor, temporary = tempfile.mkstemp(prefix=".development-client-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as stream:
            json.dump({"api_url": f"http://127.0.0.1:{port}", "token": token,
                       "pid": os.getpid(), "launch_id": launch_id}, stream)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return launch_id


def clear_development_client(project_dir: Path, launch_id: str) -> None:
    path = project_dir / CLIENT_FILE
    try:
        values = json.loads(path.read_text())
        if isinstance(values, dict) and values.get("launch_id") == launch_id:
            path.unlink()
    except (OSError, ValueError):
        pass


def configure_development_client(path: Path) -> str:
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
        os.kill(pid, 0)
    except (OSError, KeyError, TypeError, ValueError):
        raise RuntimeError(
            "No current developer API connection. Start or restart 'MetaTables: API (18473) + Admin (19473)' first."
        ) from None
    os.environ["METATABLES_API_URL"] = values["api_url"]
    os.environ["METATABLES_LOCAL_TOKEN"] = token
    return values["api_url"]
