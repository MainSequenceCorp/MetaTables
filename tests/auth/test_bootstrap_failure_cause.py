"""An unexpected runtime database failure names its cause; driver text stays in the redacted log."""
import logging
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.exc import OperationalError

from metatables.api.app.bootstrap import BootstrapError, RuntimeBootstrap

PASSWORD = "hunter2-runtime-login"
DSN = f"postgresql://metatables:{PASSWORD}@db.internal.test:5432/runtime"


class ServerError(Exception):
    """A DBAPI error carrying the server's SQLSTATE and primary message, as psycopg does."""

    pgcode = "28P01"
    diag = SimpleNamespace(message_primary='password authentication failed for user "metatables"')


def failing_target(tmp_path, failure):
    """A runtime target whose database connection raises `failure`."""
    config = SimpleNamespace(local_mode=True, configuration_path=tmp_path / "configuration.yaml")
    target = RuntimeBootstrap(config, None)
    target.candidate = {"display_name": "runtime", "class_type": "postgresql",
                        "configuration": {"host": "db.internal.test"}}

    def connect():
        raise failure

    target.open_engine = lambda create=False: SimpleNamespace(connect=connect)
    return target


def logged(caplog):
    return [record for record in caplog.records if record.name == "metatables.bootstrap"]


def test_inspection_failure_names_its_type_and_logs_the_redacted_traceback(tmp_path, caplog):
    failure = OperationalError(None, None, RuntimeError(f'connection failed: invalid connection string "{DSN}"'))
    target = failing_target(tmp_path, failure)
    with caplog.at_level(logging.ERROR, logger="metatables.bootstrap"):
        target.inspect()
    assert target.status == "unavailable"
    assert target.error.startswith("Cannot verify the selected database or its Alembic history (OperationalError). ")
    # Callers (Settings, runtime-context, the Job's error line) never see driver text.
    assert "db.internal.test" not in target.error and PASSWORD not in target.error
    [record] = logged(caplog)
    assert record.levelno == logging.ERROR
    message = record.getMessage()
    assert message.startswith("Cannot verify the selected database or its Alembic history (OperationalError).\n")
    assert "Traceback (most recent call last):" in message and ", in connect\n" in message
    assert "sqlalchemy.exc.OperationalError: (builtins.RuntimeError) connection failed" in message
    assert "postgresql://metatables:[redacted]@db.internal.test:5432/runtime" in message
    assert PASSWORD not in caplog.text


def test_inspection_failure_names_the_database_server_answer(tmp_path, caplog):
    failure = OperationalError(None, None, ServerError(f"FATAL: password authentication failed; dsn={DSN}"))
    target = failing_target(tmp_path, failure)
    with caplog.at_level(logging.ERROR, logger="metatables.bootstrap"):
        target.inspect()
    assert ('(OperationalError 28P01: password authentication failed for user "metatables")'
            in target.error)
    assert PASSWORD not in target.error and "dsn" not in target.error
    assert PASSWORD not in caplog.text


def test_runtime_upgrade_fails_with_the_cause(tmp_path, caplog):
    # `metatables runtime upgrade` prints this BootstrapError and fails the Job.
    failure = OperationalError(None, None, RuntimeError(f"could not connect to {DSN}: timeout expired"))
    target = failing_target(tmp_path, failure)
    with caplog.at_level(logging.ERROR, logger="metatables.bootstrap"), pytest.raises(BootstrapError) as raised:
        target.migrate(uuid4())
    assert str(raised.value).startswith("Cannot verify the selected database or its Alembic history (OperationalError). ")
    assert PASSWORD not in str(raised.value)
    records = logged(caplog)
    assert records and all("timeout expired" in record.getMessage() for record in records)
    assert PASSWORD not in caplog.text
