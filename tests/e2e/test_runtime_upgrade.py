"""`metatables runtime upgrade`: the deploy-time upgrade of the Settings runtime."""

from uuid import UUID

import pytest

import metatables.api.app.bootstrap as bootstrap
import metatables.runtime as runtime
from metatables.cli import app as cli
from metatables.endpoint import ApiNotDeployedError

USER = "6f0c6c4e-8a52-4a8e-9f62-4f2b5a7f0e11"
CANDIDATE = {"display_name": "Runtime", "class_type": "postgresql", "configuration": {"host": "db"}}


def context(**changes):
    value = {"local_mode": False, "is_admin": True, "user_uid": USER,
             "bootstrap": {"active": True, "candidate": CANDIDATE, "selected_source_uid": "source"}}
    return value | changes


def no_ddl(*_):
    pytest.fail("the upgrade must not touch the database")


def test_upgrade_targets_the_active_settings_data_source(monkeypatch):
    calls = []
    monkeypatch.setattr(runtime, "get_runtime_status", context)
    monkeypatch.setattr(bootstrap, "upgrade_selected_runtime", lambda *args: calls.append(args) or {"status": "upgraded"})
    assert cli._upgrade_runtime() == {"status": "upgraded"}
    assert calls == [(CANDIDATE, "source", UUID(USER))]


def test_first_deployment_has_nothing_to_upgrade(monkeypatch):
    def not_deployed():
        raise ApiNotDeployedError("No visible FastAPI deployment named 'metatables'.")

    monkeypatch.setattr(runtime, "get_runtime_status", not_deployed)
    monkeypatch.setattr(bootstrap, "upgrade_selected_runtime", no_ddl)
    assert cli._upgrade_runtime()["status"] == "skipped"


def test_runtime_without_activation_is_left_to_settings(monkeypatch):
    monkeypatch.setattr(runtime, "get_runtime_status", lambda: context(bootstrap={"active": False, "candidate": CANDIDATE}))
    monkeypatch.setattr(bootstrap, "upgrade_selected_runtime", no_ddl)
    assert cli._upgrade_runtime()["status"] == "skipped"


@pytest.mark.parametrize(("changes", "message"), [({"is_admin": False}, "admin"), ({"local_mode": True}, "hosted"),
                                                  ({"bootstrap": {"active": True}}, "configuration")])
def test_refuses_before_any_ddl(monkeypatch, changes, message):
    monkeypatch.setattr(runtime, "get_runtime_status", lambda: context(**changes))
    monkeypatch.setattr(bootstrap, "upgrade_selected_runtime", no_ddl)
    with pytest.raises(RuntimeError, match=message):
        cli._upgrade_runtime()
