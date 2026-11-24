"""Examples reuse the launcher's private transport without manual token prompts."""

import json
import os

import pytest

from metatables.api.app.development_client import (
    clear_development_client,
    configure_development_client,
    publish_development_client,
)
from metatables.local.connection import running_server


def test_connection_is_private_current_and_does_not_replace_sdk_session(tmp_path, monkeypatch):
    monkeypatch.setenv("MAINSEQUENCE_ACCESS_TOKEN", "sdk-session")
    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18500")
    monkeypatch.setenv("METATABLES_LOCAL_TOKEN", "stale-token")
    path = tmp_path / "server.json"
    launch = publish_development_client(path, port=18474, token="x" * 48)
    assert path.stat().st_mode & 0o777 == 0o600
    assert configure_development_client(path) == "http://127.0.0.1:18474"
    assert os.environ["METATABLES_API_URL"] == "http://127.0.0.1:18474"
    assert os.environ["METATABLES_LOCAL_TOKEN"] == "x" * 48
    assert os.environ["MAINSEQUENCE_ACCESS_TOKEN"] == "sdk-session"
    assert running_server(path)["api_url"] == "http://127.0.0.1:18474"
    clear_development_client(path, launch)
    assert not path.exists()
    assert running_server(path) is None


def test_old_launcher_cleanup_cannot_remove_new_connection(tmp_path):
    path = tmp_path / "server.json"
    old = publish_development_client(path, port=18473, token="x" * 48)
    current = publish_development_client(path, port=18474, token="y" * 48)
    clear_development_client(path, old)
    assert json.loads(path.read_text())["launch_id"] == current
    clear_development_client(path, current)


@pytest.mark.parametrize("problem", ["missing", "public", "dead", "remote", "malformed", "symlink"])
def test_unusable_connection_fails_immediately_without_printing_tokens(tmp_path, problem):
    path = tmp_path / "server.json"
    publish_development_client(path, port=18473, token="private-token-" * 4)
    if problem == "missing":
        path.unlink()
    elif problem == "public":
        path.chmod(0o644)
    elif problem == "malformed":
        path.write_text("[]")
    elif problem == "symlink":
        original = path.with_suffix(".saved")
        path.rename(original)
        path.symlink_to(original)
    else:
        values = json.loads(path.read_text())
        values.update({"pid": 999999999} if problem == "dead" else {"api_url": "https://outside.example"})
        path.write_text(json.dumps(values))
    with pytest.raises(RuntimeError, match="Start or restart") as failure:
        configure_development_client(path)
    assert "private-token" not in str(failure.value)
