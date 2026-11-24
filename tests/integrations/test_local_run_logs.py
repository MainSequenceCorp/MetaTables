"""File capture concurrency, scoping, bounds and failure isolation."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import structlog.contextvars as cvars
from mainsequence.logconf import logger

from metatables.local.run_logs import LocalLogWriter, destroy_store, ensure_store, read_local
from metatables.updaters.run_logging import _handlers, run_log_context


def context(run):
    return run_log_context(
        run,
        update_uid="update",
        output_table_uid="table",
        update_hash="hash",
        execution_uid="execution",
    )


def test_nested_and_concurrent_contexts_restore_and_capture_once(tmp_path):
    capture = ensure_store(tmp_path / "runtime.sqlite", str(uuid4()))
    parent, child = [
        SimpleNamespace(uid=str(uuid4()), log_capture=capture.model_dump()) for _ in range(2)
    ]
    prior = cvars.get_contextvars()
    with cvars.bound_contextvars(data={"existing": "kept"}):
        with context(parent):
            logger.info("parent.before")
            with context(child):
                logger.info("child.event", data={"custom": 1, "metatables": {"custom": 2}})
            with ThreadPoolExecutor(max_workers=2) as pool:
                # Explicitly propagate the submitting thread's context.
                futures = [
                    pool.submit(copy_context().run, logger.info, f"worker.{index}")
                    for index in range(2)
                ]
                for future in futures:
                    future.result()
            with context(parent):
                logger.info("parent.nested")
            logger.info("parent.after")
    assert cvars.get_contextvars() == prior and not _handlers
    parent_rows, _, status, _ = read_local(capture, parent.uid, lambda row: True, [0])
    child_rows, _, _, _ = read_local(capture, child.uid, lambda row: True, [0])
    assert status == "available"
    assert len([row for row in parent_rows if row["event"] == "parent.nested"]) == 1
    assert len([row for row in parent_rows if row["event"].startswith("worker.")]) == 2
    assert not any(row["event"] == "child.event" for row in parent_rows)
    child_event = next(row for row in child_rows if row["event"] == "child.event")
    assert child_event["context"]["data"] == {
        "existing": "kept",
        "custom": 1,
        "metatables": {
            "update_uid": "update",
            "output_table_uid": "table",
            "update_hash": "hash",
            "execution_uid": "execution",
            "custom": 2,
        },
    }


def test_multiple_writers_do_not_overwrite_and_retention_is_explicit(tmp_path, monkeypatch):
    capture = ensure_store(tmp_path / "runtime.sqlite", str(uuid4()))
    run_uid = str(uuid4())

    def work(index):
        writer = LocalLogWriter(capture, run_uid)
        for number in range(10):
            writer.write(
                {
                    "timestamp": "2026-09-29T12:00:00Z",
                    "operation_uid": run_uid,
                    "event": f"{index}.{number}",
                }
            )
        writer.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(work, range(4)))
    rows, _, status, _ = read_local(capture, run_uid, lambda row: True, [0])
    assert len(rows) == 40 and len({row["event"] for row in rows}) == 40 and status == "available"
    monkeypatch.setattr("metatables.local.run_logs.MAX_STORE_FILES", 2)
    rows, _, status, _ = read_local(capture, run_uid, lambda row: True, [0])
    assert len(rows) == 20 and status == "partial"


def test_failed_capture_does_not_replace_producer_result_or_exception(tmp_path):
    capture = ensure_store(tmp_path / "runtime.sqlite", str(uuid4()))
    run = SimpleNamespace(uid=str(uuid4()), log_capture=capture.model_dump())
    with context(run) as state:
        destroy_store(tmp_path / "runtime.sqlite", capture.workspace_uid)
        logger.info("after.destroy")
    assert state["status"] == "unavailable"
    with pytest.raises(ValueError, match="original producer error"):
        with context(run):
            raise ValueError("original producer error")
    assert not _handlers


def test_symlink_capture_and_read_cannot_escape_store(tmp_path):
    capture = ensure_store(tmp_path / "runtime.sqlite", str(uuid4()))
    run_uid = str(uuid4())
    target = tmp_path / "outside"
    target.mkdir()
    (Path(capture.directory) / run_uid).symlink_to(target, target_is_directory=True)
    with pytest.raises(RuntimeError):
        LocalLogWriter(capture, run_uid)
    with pytest.raises(RuntimeError):
        read_local(capture, run_uid, lambda row: True, [0])
    assert not list(target.iterdir())


def test_oversized_records_and_read_budget_report_bounds(tmp_path, monkeypatch):
    capture = ensure_store(tmp_path / "runtime.sqlite", str(uuid4()))
    run_uid = str(uuid4())
    writer = LocalLogWriter(capture, run_uid)
    writer.write(
        {
            "timestamp": "2026-09-29T12:00:00Z",
            "operation_uid": run_uid,
            "event": "large.event",
            "data": {str(i): "a" * 16000 for i in range(10)},
        }
    )
    writer.close()
    rows, _, status, truncated = read_local(capture, run_uid, lambda row: True, [0])
    assert status == "available" and not truncated
    assert "64 KiB" in rows[0]["message"]
    monkeypatch.setattr("metatables.local.run_logs.MAX_READ_BYTES", 10)
    rows, _, _, truncated = read_local(capture, run_uid, lambda row: True, [0])
    assert truncated and rows == []


def test_independent_processes_share_the_runtime_store(tmp_path):
    import json
    import subprocess
    import sys

    capture = ensure_store(tmp_path / "runtime.sqlite", str(uuid4()))
    run_uid = str(uuid4())
    script = """import json, sys
from metatables.local.run_logs import LocalLogWriter
from metatables.contracts.log import LogCapture
writer = LocalLogWriter(LogCapture.model_validate(json.loads(sys.argv[1])), sys.argv[2])
for number in range(3):
    writer.write({"timestamp": "2026-09-29T12:00:00Z", "event": sys.argv[3] + str(number), "operation_uid": sys.argv[2]})
writer.close()
"""
    processes = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                script,
                json.dumps(capture.model_dump()),
                run_uid,
                f"process-{i}-",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for i in range(2)
    ]
    for process in processes:
        _, stderr = process.communicate(timeout=30)
        assert process.returncode == 0, stderr
    rows, _, status, _ = read_local(capture, run_uid, lambda row: True, [0])
    assert status == "available" and len(rows) == 6
    assert len({row["event"] for row in rows}) == 6
