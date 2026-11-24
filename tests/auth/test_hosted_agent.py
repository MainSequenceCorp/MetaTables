"""The API names the Harness Agent its own branch deploys (ADR 0019)."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from metatables.api.app.platform_cache import PlatformCache
from metatables.api.app.routes import runtime_context as route
from metatables.contracts.runtime import HostedAgent

BRANCH = "branch-uid"


@pytest.fixture
def platform(monkeypatch):
    from mainsequence import code_repository_context
    from mainsequence.client import agent_runtime_models

    agents = []
    monkeypatch.setattr(code_repository_context, "get_code_repository_context",
                        lambda: SimpleNamespace(code_repository_branch_uid=BRANCH))
    monkeypatch.setattr(agent_runtime_models.Agent, "filter",
                        classmethod(lambda cls, timeout=None, **kwargs: list(agents)))
    return agents


def agent(branch, name="MetaTables Analyst"):
    return SimpleNamespace(uid=str(uuid4()), name=name, code_repository_branch_uid=branch)


def test_the_agent_of_the_api_branch_is_named_and_others_are_ignored(platform):
    own = agent(BRANCH)
    platform.extend([agent("other-branch", name="Other"), own])

    assert route.branch_agent() == HostedAgent(uid=own.uid, name=own.name, status="verified")


def test_platform_agent_reads_without_the_retired_runtime_update_are_named(monkeypatch):
    # The platform no longer returns runtime_update; SDK 9.0.30 and earlier required it.
    import json
    from pathlib import Path

    from mainsequence import code_repository_context
    from mainsequence.client import agent_runtime_models

    card = json.loads((Path(__file__).resolve().parents[2] / ".agents/agent_card.json").read_text())
    read = {"uid": str(uuid4()), "name": card["name"], "description": card["description"],
            "agent_card": card, "llm_thinking": "low", "repository_branch": "development",
            "organization_environment_uid": None, "organization_environment_name": None,
            "code_repository_branch_uid": BRANCH, "orm_class": "Agent"}
    monkeypatch.setattr(code_repository_context, "get_code_repository_context",
                        lambda: SimpleNamespace(code_repository_branch_uid=BRANCH))
    monkeypatch.setattr(agent_runtime_models.Agent, "filter", classmethod(
        lambda cls, timeout=None, **kwargs: [cls.model_validate(read)]))

    assert route.branch_agent() == HostedAgent(uid=read["uid"], name=card["name"], status="verified")


def test_no_agent_on_the_api_branch_is_not_found(platform):
    platform.append(agent("other-branch"))

    assert route.branch_agent() == HostedAgent(uid=None, status="not_found")


def test_a_failed_lookup_is_unavailable_and_not_cached(monkeypatch):
    calls = []

    def failing():
        calls.append(1)
        raise RuntimeError("platform unavailable")

    monkeypatch.setattr(route, "branch_agent", failing)
    cache = PlatformCache()
    environment_uid = uuid4()

    for _ in range(2):
        assert route.cached_agent(cache, environment_uid) == HostedAgent(uid=None, status="unavailable")
    assert len(calls) == 2
    assert route.cached_agent(cache, None) == HostedAgent(uid=None, status="not_configured")
