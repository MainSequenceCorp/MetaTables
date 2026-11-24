"""Runtime-owned JSONL storage shared by the local writer and API reader.

All mutations use an adjacent advisory lock. Writers never recreate a missing
store and validate its generation under that lock, including after destruction.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import stat
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID, uuid4

from metatables.contracts.log import (
    MAX_READ_BYTES,
    MAX_RECORD_BYTES,
    MAX_ROWS,
    MAX_SEGMENT_BYTES,
    MAX_STORE_BYTES,
    MAX_STORE_FILES,
    RETENTION_SECONDS,
    LogCapture,
    log_row,
    redact,
)


class LogStoreError(RuntimeError):
    pass


def store_path(database: Path) -> Path:
    return database.with_name(database.name + ".logs")


def _plain(path: Path, *, directory=False) -> None:
    if path.is_symlink() or (
        path.exists() and (not path.is_dir() if directory else not path.is_file())
    ):
        raise LogStoreError("Log storage requires ordinary workspace files.")


@contextmanager
def store_lock(root: Path):
    if not root.is_absolute() or root.parent.resolve() != root.parent:
        raise LogStoreError("Log directory is not a canonical local path.")
    _plain(root, directory=True)
    with os.fdopen(
        os.open(str(root) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "a"
    ) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _read_json(path: Path):
    _plain(path)
    with path.open() as stream:
        return json.load(stream)


def _write_json(path: Path, value):
    _plain(path)
    with os.fdopen(
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "w"
    ) as stream:
        json.dump(value, stream)


def _validate(capture: LogCapture) -> Path:
    root = Path(capture.directory or "")
    marker = _read_json(root / "store.json")
    if marker != {"store_uid": capture.store_uid, "workspace_uid": capture.workspace_uid}:
        raise LogStoreError("The local log store changed or was destroyed.")
    return root


def ensure_store(database: Path, workspace_uid: str) -> LogCapture:
    root = store_path(database)
    with store_lock(root):
        root.mkdir(mode=0o700, exist_ok=True)
        marker = root / "store.json"
        if not marker.exists():
            _write_json(marker, {"workspace_uid": workspace_uid, "store_uid": str(uuid4())})
        value = _read_json(marker)
        if value.get("workspace_uid") != workspace_uid:
            raise LogStoreError("Log directory belongs to another workspace.")
        return LogCapture(mode="local", directory=str(root), **value)


def destroy_store(database: Path, workspace_uid: str):
    root = store_path(database)
    if not root.exists() and not root.is_symlink():
        return
    with store_lock(root):
        if _read_json(root / "store.json").get("workspace_uid") != workspace_uid:
            raise LogStoreError("Log directory belongs to another workspace.")
        for path in root.rglob("*"):
            _plain(path, directory=path.is_dir())
        shutil.rmtree(root)


def _run_path(root: Path, run_uid: str):
    path = root / str(UUID(run_uid))
    _plain(path, directory=True)
    return path


def _prune(root: Path):
    files = []
    for folder in root.iterdir():
        if folder.name == "store.json":
            continue
        _plain(folder, directory=True)
        for path in folder.iterdir():
            _plain(path)
            if path.suffix == ".jsonl":
                info = path.stat()
                files.append((info.st_mtime, path, info.st_size))
    files.sort(key=lambda item: (item[0], str(item[1])))
    size, count = sum(item[2] for item in files), len(files)
    for modified, path, length in files:
        if (
            modified < time.time() - RETENTION_SECONDS
            or size > MAX_STORE_BYTES
            or count > MAX_STORE_FILES
        ):
            path.unlink()
            _write_json(path.parent / "retention.json", {"expired_segments": True})
            size -= length
            count -= 1
    # Metadata-only old runs need no retained directory. Never remove a live writer's
    # directory; stale writers still fail their generation check after destruction.
    for folder in root.iterdir():
        if folder.is_dir() and folder.stat().st_mtime < time.time() - RETENTION_SECONDS:
            if not list(folder.glob("*.jsonl")):
                shutil.rmtree(folder)


class LocalLogWriter:
    def __init__(self, capture: LogCapture, run_uid: str):
        self.capture, self.run_uid = capture, str(UUID(run_uid))
        self.writer_uid = str(uuid4())
        self.segment = 0
        self.next_prune = 0.0
        root = Path(capture.directory or "")
        with store_lock(root):
            _validate(capture)
            folder = _run_path(root, self.run_uid)
            folder.mkdir(mode=0o700, exist_ok=True)
            self._status(folder, "capturing")

    def _status(self, folder, status):
        _write_json(folder / (self.writer_uid + ".json"), {"status": status, "time": time.time()})

    def write(self, record: dict):
        value = redact(record)
        encoded = (json.dumps(value, default=str, ensure_ascii=False) + "\n").encode("utf-8")
        if len(encoded) > MAX_RECORD_BYTES:
            value = {
                key: str(value.get(key, ""))[:limit]
                for key, limit in (
                    ("timestamp", 80),
                    ("level", 16),
                    ("event", 512),
                    ("operation_uid", 36),
                )
            }
            value["message"] = "Log record exceeded the 64 KiB record limit."
            value["truncated"] = True
            encoded = (json.dumps(value) + "\n").encode()
        root = Path(self.capture.directory or "")
        with store_lock(root):
            _validate(self.capture)
            folder = _run_path(root, self.run_uid)
            if not folder.exists():
                raise LogStoreError("Log run expired or was destroyed.")
            path = folder / f"{self.writer_uid}-{self.segment:06d}.jsonl"
            _plain(path)
            if path.exists() and path.stat().st_size + len(encoded) > MAX_SEGMENT_BYTES:
                self.segment += 1
                path = folder / f"{self.writer_uid}-{self.segment:06d}.jsonl"
            new_segment = not path.exists()
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "ab") as stream:
                stream.write(encoded)
            # Prune under the writer lock so a destroyed/rotated store cannot race.
            if new_segment or time.monotonic() >= self.next_prune:
                _prune(root)
                self.next_prune = time.monotonic() + 60

    def close(self, status="complete"):
        root = Path(self.capture.directory or "")
        with store_lock(root):
            _validate(self.capture)
            folder = _run_path(root, self.run_uid)
            if folder.exists():
                self._status(folder, status)


def read_local(capture: LogCapture, run_uid: str, matches, budget: list[int]):
    root = Path(capture.directory or "")
    rows, segments, issues = [], [], []
    with store_lock(root):
        _validate(capture)
        _prune(root)
        folder = _run_path(root, run_uid)
        if not folder.exists():
            return rows, segments, "unavailable", False
        paths = sorted(folder.glob("*.jsonl"))
        statuses = [_read_json(path).get("status") for path in folder.glob("*.json")]
        expired = (folder / "retention.json").exists()
        truncated = False
        for path in paths:
            _plain(path)
            info = path.stat()
            segments.append((str(path), info.st_ino))
            with path.open("rb") as stream:
                line_number = 0
                while True:
                    line = stream.readline(MAX_RECORD_BYTES + 1)
                    if not line:
                        break
                    line_number += 1
                    budget[0] += len(line)
                    if budget[0] > MAX_READ_BYTES or len(rows) >= MAX_ROWS:
                        truncated = True
                        break
                    if len(line) > MAX_RECORD_BYTES:
                        issues.append("damaged")
                        truncated = True
                        break
                    if not line.endswith(b"\n"):
                        if statuses and all(status == "complete" for status in statuses):
                            issues.append("damaged")
                        break  # Active writer or crash: do not parse partial JSON.
                    try:
                        record = json.loads(line)
                        if record.get("operation_uid") != run_uid:
                            continue
                        row = log_row(record, uid=f"{path.name}:{line_number}", run_uid=run_uid)
                        if matches(row):
                            rows.append(row)
                    except (ValueError, TypeError, AttributeError, OverflowError):
                        issues.append("damaged")
            if truncated:
                break
        status = (
            "damaged"
            if issues
            else "unavailable"
            if "failed" in statuses
            else "partial"
            if expired and paths
            else "expired"
            if expired
            else "available"
            if paths or statuses
            else "unavailable"
        )
        return rows, segments, status, truncated


def segments_exist(segments):
    for filename, inode in segments:
        path = Path(filename)
        try:
            if (
                path.is_symlink()
                or not stat.S_ISREG(path.stat().st_mode)
                or path.stat().st_ino != inode
            ):
                return False
        except OSError:
            return False
    return True
