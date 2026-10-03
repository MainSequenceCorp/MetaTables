"""`metatables runtime upgrade`: the deployment gate for the declared runtime database."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

import metatables.api.app.bootstrap as bootstrap
from metatables.api.app.bootstrap import BootstrapError, RuntimeBootstrap, deploy_runtime_database
from metatables.api.app.configuration import DEPLOYMENT_CONFIGURATION
from metatables.cli import app as cli

USER = uuid4()
SOURCE = uuid4()
CANDIDATE = {"display_name": "development", "class_type": "timescale_db", "configuration": {"host": "db"}}


@pytest.fixture
def gate(monkeypatch):
    calls = []

    def declared(self):
        calls.append(("declared", self.config.configuration_path, self.config.local_mode))
        return CANDIDATE

    def configure(self, candidate, owner):
        calls.append(("configure", candidate, owner))
        self.current, self.status = list(revisions["before"]), "ready" if revisions["before"] else "migration_required"

    def migrate(self, user_uid):
        calls.append(("migrate", user_uid))
        self.current, self.uid, self.status = list(revisions["after"]), SOURCE, "ready"

    revisions = {"before": ["0009"], "after": ["0009"]}
    monkeypatch.setattr(RuntimeBootstrap, "initial_candidate", declared)
    monkeypatch.setattr(RuntimeBootstrap, "configure", configure)
    monkeypatch.setattr(RuntimeBootstrap, "migrate", migrate)
    monkeypatch.setattr(RuntimeBootstrap, "close", lambda self: calls.append(("close",)))
    return SimpleNamespace(calls=calls, revisions=revisions)


def test_every_deployment_verifies_migrates_and_registers(gate):
    # Even an up-to-date database is migrated and registered again, so a
    # changed declaration or a rotated password is applied by this deployment.
    assert deploy_runtime_database(USER) == {"status": "up_to_date", "previous_revisions": ["0009"],
                                             "revisions": ["0009"], "data_source_uid": str(SOURCE)}
    assert gate.calls == [("declared", DEPLOYMENT_CONFIGURATION, False), ("configure", CANDIDATE, USER),
                          ("migrate", USER), ("close",)]


@pytest.mark.parametrize(("before", "after", "status"), [([], ["0009"], "initialized"),
                                                          (["0008"], ["0009"], "upgraded")])
def test_first_deployment_initializes_and_later_ones_upgrade(gate, before, after, status):
    gate.revisions.update(before=before, after=after)
    result = deploy_runtime_database(USER)
    assert result["status"] == status and result["previous_revisions"] == before and result["revisions"] == after


def test_missing_declaration_fails_the_deployment_before_any_ddl(monkeypatch):
    def undeclared(self):
        self.error = "This deployment declares no runtime database."
    monkeypatch.setattr(RuntimeBootstrap, "initial_candidate", undeclared)
    monkeypatch.setattr(RuntimeBootstrap, "migrate", lambda *_: pytest.fail("the gate must not touch the database"))
    with pytest.raises(BootstrapError, match="declares no runtime database"):
        deploy_runtime_database(USER)


def test_job_registers_the_runtime_as_its_sdk_user(monkeypatch):
    monkeypatch.setattr("metatables.api.app.runtime.resolve_sdk_user_identity", lambda: SimpleNamespace(user_uid=USER))
    monkeypatch.setattr(bootstrap, "deploy_runtime_database", lambda user_uid: {"status": "up_to_date", "user": user_uid})
    assert cli._upgrade_runtime() == {"status": "up_to_date", "user": USER}
