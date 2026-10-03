"""Private files and process locks shared by the local launcher and API tooling."""

import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Mapping


def local_storage_root(values: Mapping[str, str] | None = None) -> Path:
    """The laptop's local runtime directory, shared by every checkout."""
    values = os.environ if values is None else values
    return Path(values.get("METATABLES_LOCAL_STORAGE_DIR") or Path.home() / ".local/share/metatables").expanduser().resolve()


def write_private_json(path: Path, values: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=f'.{path.name}-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w') as stream:
            json.dump(values, stream, sort_keys=True)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def process_lock(path: Path, *, timeout: float = 0, shared: bool = False):
    """Lock a stable inode; never unlink a lock another process may be using."""
    if os.name != 'posix':
        raise RuntimeError('The local process launcher currently requires macOS or Linux.')
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'a+') as stream:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(stream, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise RuntimeError(f'Another MetaTables process is using {path.parent}. Stop it before changing this installation or launching this project again.') from exc
                time.sleep(0.1)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)
