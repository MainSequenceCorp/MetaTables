"""The runtime switch previews its hosted Environment without changing mode."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import Response

from metatables.api.app.auth.boundary import AdmittedCaller
from metatables.api.app.platform_cache import PlatformCache
from metatables.api.app.routes import runtime_context as route
from metatables.runtime_contract import HostedEnvironment, RuntimeContext


def test_developer_target_uses_the_sdk_repository_environment(monkeypatch):
    from mainsequence import code_repository_context
    from mainsequence.client.models_user import OrganizationEnvironment

    uid = str(uuid4())
    monkeypatch.setattr(code_repository_context, "get_code_repository_context",
                        lambda: SimpleNamespace(organization_environment_uid=uid))
    def lookup(cls, supplied_uid, timeout=None):
        assert supplied_uid == uid
        return SimpleNamespace(uid=uid, name="Development", is_production=False,
                               required_repository_branch="main")
    monkeypatch.setattr(OrganizationEnvironment, "get_by_uid", classmethod(lookup))
    environment = route.developer_hosted_environment(PlatformCache())
    assert environment.uid == uid
    assert environment.name == "Development"
    assert environment.status == "verified"


@pytest.mark.parametrize("failure", [False, True])
def test_target_resolution_does_not_invent_an_environment(monkeypatch, failure):
    from mainsequence import code_repository_context

    def context():
        if failure:
            raise RuntimeError("private SDK diagnostics")
        return SimpleNamespace(organization_environment_uid=None)
    monkeypatch.setattr(code_repository_context, "get_code_repository_context", context)
    environment = route.developer_hosted_environment(PlatformCache())
    assert environment.uid is None
    assert environment.status == ("unavailable" if failure else "not_configured")
    assert "private SDK diagnostics" not in environment.model_dump_json()


@pytest.mark.parametrize("local,switch_available", [(True, True), (True, False), (False, True)])
def test_runtime_descriptor_distinguishes_switch_target_from_active_environment(monkeypatch, local, switch_available):
    from metatables.api.app.configuration import DeploymentConfiguration
    from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError

    uid = uuid4()
    environment = HostedEnvironment(uid=str(uid), name="Development", status="verified")
    state = SimpleNamespace(config=SimpleNamespace(local_mode=local, developer_mode=True,
        configuration_path=None, expected_host="127.0.0.1:18473"), workspace=None, bootstrap=None, hosted_bootstrap=None,
        binding=SimpleNamespace(source_uid=None), environment_cache=PlatformCache(),
        credential_store=SimpleNamespace(descriptor=lambda: dict(provider="unconfigured", status="uninitialized", error=None)))
    control = SimpleNamespace(instance_id="worker", error=None, shutdown=lambda: None) if switch_available else None
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(runtime=state, runtime_control=control)),
                              base_url="http://127.0.0.1:18473/")
    monkeypatch.setattr(DeploymentConfiguration, "load", classmethod(lambda cls, path: SimpleNamespace(local_mode_available=True)))
    def target(cache):
        assert local and switch_available
        return environment
    monkeypatch.setattr(route, "developer_hosted_environment", target)
    monkeypatch.setattr(route, "verified_environment", lambda supplied_uid: environment)
    def provider(state):
        raise DataSourceIntegrationError("default_data_source_not_configured")
    monkeypatch.setattr(route, "data_source_provider", provider)
    response = Response()
    context = RuntimeContext.model_validate(route.runtime_context(request, response,
        caller=AdmittedCaller(user_uid=uuid4(), environment_uid=uid)))
    assert context.local_mode is local
    assert context.hosted_environment == (None if local else environment)
    assert context.hosted_environment_target == (environment if not local or switch_available else None)
    assert response.headers["cache-control"] == "no-store"
