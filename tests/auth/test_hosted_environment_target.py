"""The runtime descriptor reports only the active API's hosted Environment and Agent."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import Response

from metatables.api.app.auth.boundary import AdmittedCaller
from metatables.api.app.platform_cache import PlatformCache
from metatables.api.app.routes import runtime_context as route
from metatables.contracts.runtime import HostedAgent, HostedEnvironment, RuntimeContext


@pytest.mark.parametrize("local", [True, False])
def test_runtime_descriptor_reports_the_active_environment_only_when_hosted(monkeypatch, local):
    from metatables.api.app.configuration import DeploymentConfiguration
    from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError

    uid = uuid4()
    environment = HostedEnvironment(uid=str(uid), name="Development", status="verified")
    agent = HostedAgent(uid=str(uuid4()), name="MetaTables Analyst", status="verified")
    state = SimpleNamespace(config=SimpleNamespace(local_mode=local, developer_mode=True,
        configuration_path=None, expected_host="127.0.0.1:18473"), workspace=None, bootstrap=None,
        binding=SimpleNamespace(source_uid=None), environment_cache=PlatformCache(), agent_cache=PlatformCache(),
        credential_store=SimpleNamespace(descriptor=lambda: dict(provider="unconfigured", status="uninitialized", error=None)))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(runtime=state, runtime_control=None)),
                              base_url="http://127.0.0.1:18473/")
    monkeypatch.setattr(DeploymentConfiguration, "load", classmethod(lambda cls, path: SimpleNamespace(local_mode_available=True)))
    monkeypatch.setattr(route, "verified_environment", lambda supplied_uid: environment)
    monkeypatch.setattr(route, "branch_agent", lambda: agent)
    def provider(state):
        raise DataSourceIntegrationError("default_data_source_not_configured")
    monkeypatch.setattr(route, "data_source_provider", provider)
    response = Response()
    context = RuntimeContext.model_validate(route.runtime_context(request, response,
        caller=AdmittedCaller(user_uid=uuid4(), environment_uid=uid)))
    assert context.local_mode is local
    assert context.hosted_environment == (None if local else environment)
    assert context.hosted_agent == (None if local else agent)
    assert response.headers["cache-control"] == "no-store"
