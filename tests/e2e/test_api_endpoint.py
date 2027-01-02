"""Exercise discovery at the public SDK boundary, with no platform side effects."""

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from metatables import DataSource, MetaTable, TimeIndexMetaTable
from metatables.client import endpoint


def workflow(name):
    return f'''api_version: "3.0.0"
name: unrelated-workflow-title
resources:
  - key: unrelated-resource-key
    kind: fastapi
    spec:
      source_path: api/{name}/main.py
      automatic_deployment: true
'''


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.delenv("METATABLES_API_URL", raising=False)
    monkeypatch.delenv("METATABLES_LOCAL_TOKEN", raising=False)
    endpoint.reset_api_endpoint()
    yield
    endpoint.reset_api_endpoint()


@pytest.fixture
def platform(monkeypatch):
    from mainsequence import code_repository_context
    from mainsequence.client import CodeRepositoryBranch, ResourceRelease

    calls = []
    release = ResourceRelease(uid="release-uid", name="research-api", release_kind="fastapi",
                              code_repository_branch_uid="api-branch")
    context = SimpleNamespace(organization_environment_uid="development", repository_branch="application")
    branches = {"api-branch": "development"}
    class Admission(SimpleNamespace):
        @property
        def can_request(self):
            return self.state == "ready"

    access = SimpleNamespace(
        resource_release_uid=release.uid, release_kind="fastapi",
        routing=SimpleNamespace(state="routable", active_revision_uid="revision-uid"),
        runtime_access=Admission(state="ready", retry_after_ms=None, notice=None),
        runtime_presence=SimpleNamespace(phase="serving", detail="The deployed runtime is ready."),
        access={"rpc_url": "https://release.test/api/", "mode": "token", "token": "release-credential"},
    )
    def lookup(**kwargs):
        calls.append(("lookup", kwargs))
        return [release]
    def resolve(self, **kwargs):
        calls.append(("access", kwargs))
        return access
    branch_calls = []
    def owners(**kwargs):
        branch_calls.append(kwargs)
        return [CodeRepositoryBranch.model_construct(uid=uid, organization_environment_uid=branches[uid])
                for uid in kwargs['uid__in'] if uid in branches]
    monkeypatch.setattr(endpoint, "_workflow_text", lambda: workflow(release.name))
    monkeypatch.setattr(ResourceRelease, "filter_admin", lookup)
    monkeypatch.setattr(ResourceRelease, "resolve_runtime_access", resolve)
    monkeypatch.setattr(CodeRepositoryBranch, "filter", owners)
    monkeypatch.setattr(code_repository_context, "get_code_repository_context",
                        lambda: context)
    return SimpleNamespace(calls=calls, release=release, access=access, cls=ResourceRelease,
                           context=context, branches=branches, branch_calls=branch_calls)


def test_workflow_is_single_name_source_and_ignores_consumer_cwd(tmp_path, monkeypatch):
    original = endpoint.deployment_name()
    (tmp_path / '.mainsequence/workflows').mkdir(parents=True)
    (tmp_path / '.mainsequence/workflows/metatables-api.yaml').write_text(workflow('wrong-api'))
    monkeypatch.chdir(tmp_path)
    assert endpoint.deployment_name() == original


def test_the_search_service_in_the_same_workflow_is_not_the_api(monkeypatch):
    """The workflow also deploys Auto Ontology, a second FastAPI release (ADR 0038)."""
    search = workflow("auto_ontology").split("resources:\n")[1].replace("unrelated-resource-key", "auto-ontology")
    both = workflow("research-api").replace("unrelated-resource-key", "metatables") + search
    monkeypatch.setattr(endpoint, "_workflow_text", lambda: both)
    assert endpoint.deployment_name() == "research-api"
    monkeypatch.setattr(endpoint, "_workflow_text", lambda: both.replace("key: metatables", "key: renamed"))
    with pytest.raises(endpoint.ApiResolutionError):
        endpoint.deployment_name()


def test_all_models_resolve_once_in_consuming_environment_across_repositories(platform):
    assert MetaTable.get_object_url() == "https://release.test/api/meta-tables"
    assert DataSource.get_object_url() == "https://release.test/api/data-sources"
    assert TimeIndexMetaTable.get_object_url() == "https://release.test/api/time-index-meta-tables"
    assert [name for name, _ in platform.calls] == ["lookup", "access"]
    assert platform.calls[0][1] == {"name": "research-api", "release_kind": "fastapi", "timeout": 30}
    assert platform.branch_calls == [{"uid__in": ["api-branch"], "timeout": 30}]


@pytest.mark.parametrize("source", ["git", "authenticated_runtime"])
@pytest.mark.parametrize("environment_uid", ["development", "production"])
def test_same_name_in_other_environments_is_not_ambiguous(platform, monkeypatch, source, environment_uid):
    platform.context.context_source = source
    platform.context.organization_environment_uid = environment_uid
    other = platform.release.model_copy(update={"uid": "production-release", "code_repository_branch_uid": "production-branch"})
    platform.branches["production-branch"] = "production"
    monkeypatch.setattr(platform.cls, "filter_admin", lambda **kw: [other, platform.release])
    monkeypatch.setattr(platform.cls, "filter", lambda **kw: pytest.fail("Consumer branch scope used"))
    selected = platform.release if environment_uid == "development" else other
    platform.access.resource_release_uid = selected.uid
    assert endpoint.resolve_api_endpoint().release_uid == selected.uid
    assert [name for name, _ in platform.calls] == ["access"]
    assert platform.branch_calls == [{"uid__in": ["api-branch", "production-branch"], "timeout": 30}]


def test_only_visible_release_in_wrong_environment_is_never_selected(platform):
    platform.branches["api-branch"] = "production"
    with pytest.raises(endpoint.ApiResolutionError, match="No visible.*Environment 'development'") as failure:
        endpoint.get_api_url()
    assert "METATABLES_API_URL" not in str(failure.value)
    assert [name for name, _ in platform.calls] == ["lookup"]


def test_duplicate_deployments_in_same_environment_fail_before_access(platform, monkeypatch):
    duplicate = platform.release.model_copy(update={"uid": "duplicate-release"})
    monkeypatch.setattr(platform.cls, "filter_admin", lambda **kw: [platform.release, duplicate])
    with pytest.raises(endpoint.ApiResolutionError, match="More than one.*Environment 'development'") as failure:
        endpoint.get_api_url()
    assert "METATABLES_API_URL" not in str(failure.value)
    assert platform.calls == []
    assert platform.branch_calls == [{"uid__in": ["api-branch"], "timeout": 30}]


@pytest.mark.parametrize("metadata", [{"name": "wrong"}, {"release_kind": "streamlit"},
                                     {"uid": None}, {"code_repository_branch_uid": None}])
def test_invalid_release_ownership_never_reaches_access(platform, monkeypatch, metadata):
    for key, value in metadata.items():
        setattr(platform.release, key, value)
    # Keep the declared workflow target independent of the bad response name.
    monkeypatch.setattr(endpoint, "_workflow_text", lambda: workflow("research-api"))
    with pytest.raises(endpoint.ApiResolutionError, match="ownership metadata"):
        endpoint.get_api_url()
    assert [name for name, _ in platform.calls] == ["lookup"]
    assert platform.branch_calls == []


@pytest.mark.parametrize("rows", [[], ["unexpected"], ["api-branch", "api-branch"]])
def test_incomplete_or_unexpected_branch_metadata_fails_closed(platform, monkeypatch, rows):
    from mainsequence.client import CodeRepositoryBranch

    monkeypatch.setattr(CodeRepositoryBranch, "filter", lambda **kw: [
        CodeRepositoryBranch.model_construct(uid=uid, organization_environment_uid="development")
        for uid in rows])
    with pytest.raises(endpoint.ApiResolutionError, match="metadata"):
        endpoint.get_api_url()
    assert [name for name, _ in platform.calls] == ["lookup"]


def test_owner_metadata_queries_are_batched(platform, monkeypatch):
    others = [platform.release.model_copy(update={"uid": f"release-{n}", "code_repository_branch_uid": f"branch-{n}"})
              for n in range(100)]
    platform.branches.update({row.code_repository_branch_uid: "production" for row in others})
    monkeypatch.setattr(platform.cls, "filter_admin", lambda **kw: [*others, platform.release])
    assert endpoint.resolve_api_endpoint().release_uid == platform.release.uid
    assert [len(call["uid__in"]) for call in platform.branch_calls] == [100, 1]


def test_missing_environment_fails_before_any_deployment_lookup(platform):
    from mainsequence.code_repository_context import CodeRepositoryEnvironmentContextRequiredError

    platform.context.organization_environment_uid = None
    with pytest.raises(CodeRepositoryEnvironmentContextRequiredError, match="requires an Organization Environment"):
        endpoint.get_api_url()
    assert platform.calls == platform.branch_calls == []


def test_environment_change_invalidates_cache_after_pinned_operation(platform, monkeypatch):
    other = platform.release.model_copy(update={"uid": "production-release", "code_repository_branch_uid": "production-branch"})
    platform.branches["production-branch"] = "production"
    monkeypatch.setattr(platform.cls, "filter_admin", lambda **kw: [other, platform.release])
    with endpoint.api_endpoint_scope():
        first = endpoint.resolve_api_endpoint()
        platform.context.organization_environment_uid = "production"
        platform.access.resource_release_uid = other.uid
        platform.access.access["rpc_url"] = "https://production.test"
        assert endpoint.resolve_api_endpoint() is first
    second = endpoint.resolve_api_endpoint()
    assert first.release_uid == platform.release.uid
    assert second.release_uid == other.uid
    assert second.url == "https://production.test"
    assert endpoint.resolve_api_endpoint() is second
    assert len(platform.branch_calls) == 2


@pytest.mark.parametrize("url", ["http://127.0.0.1:18473", "http://localhost:18473/prefix/",
                                 "http://[::1]:18473", "https://127.0.0.1:18473"])
def test_local_override_needs_no_platform_environment(monkeypatch, url):
    from mainsequence import code_repository_context

    monkeypatch.setenv("METATABLES_API_URL", url)
    monkeypatch.setattr(code_repository_context, "get_code_repository_context", lambda: pytest.fail("Local Environment lookup"))
    monkeypatch.setattr(endpoint, "_workflow_text", lambda: pytest.fail("Local deployment lookup"))
    assert endpoint.get_api_url() == url.rstrip("/")


@pytest.mark.parametrize("url", ["https://hosted.example/api", "http://10.0.0.1:8000", "http://localhost.example"])
def test_hosted_url_cannot_bypass_environment_selection(monkeypatch, url):
    monkeypatch.setenv("METATABLES_API_URL", url)
    monkeypatch.setattr(endpoint, "_discover", lambda *args: pytest.fail("Invalid override discovery"))
    with pytest.raises(endpoint.ApiResolutionError, match="only for a loopback development API"):
        endpoint.get_api_url()


def test_override_skips_discovery_and_cannot_be_overridden_by_model_root(monkeypatch):
    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18473/prefix/")
    monkeypatch.setattr(endpoint, "_workflow_text", lambda: pytest.fail("Read workflow"))
    monkeypatch.setattr(MetaTable, "ROOT_URL", "https://wrong.test")
    assert MetaTable.get_object_url() == "http://127.0.0.1:18473/prefix/meta-tables"


@pytest.mark.parametrize("url", ["localhost:18473", "ftp://example.test", "https://u:private@example.test", "https://example.test/?token=private", "https://example.test/#fragment", "http://example.test:0", "http://example.test:99999", "http://example.test/white space"])
def test_invalid_explicit_url_never_falls_back(monkeypatch, url):
    monkeypatch.setenv("METATABLES_API_URL", url)
    monkeypatch.setattr(endpoint, "_discover", lambda _: pytest.fail("Fallback"))
    with pytest.raises(endpoint.ApiResolutionError) as failure:
        endpoint.get_api_url()
    assert "private" not in str(failure.value)


def test_concurrent_first_calls_share_one_discovery(platform, monkeypatch):
    started, proceed = threading.Event(), threading.Event()
    discover = endpoint._discover
    def blocked(generation, environment_uid, discovery_timeout):
        started.set()
        assert proceed.wait(5)
        return discover(generation, environment_uid, discovery_timeout)
    monkeypatch.setattr(endpoint, "_discover", blocked)
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(endpoint.get_api_url) for _ in range(8)]
        assert started.wait(5)
        proceed.set()
        assert {future.result() for future in futures} == {"https://release.test/api"}
    assert [name for name, _ in platform.calls] == ["lookup", "access"]


def test_failure_can_retry_and_ambiguity_is_not_cached(platform, monkeypatch):
    lookup = platform.cls.filter_admin
    for matches, message in (([], "No visible"), ([platform.release] * 2, "More than one")):
        monkeypatch.setattr(platform.cls, "filter_admin", lambda **kw: matches)
        with pytest.raises(endpoint.ApiResolutionError, match=message):
            endpoint.get_api_url()
    monkeypatch.setattr(platform.cls, "filter_admin", lookup)
    assert endpoint.get_api_url() == "https://release.test/api"


def test_override_reset_and_rename_reacquire_workflow(platform, monkeypatch):
    endpoint.get_api_url()
    monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18473")
    assert endpoint.get_api_url() == "http://127.0.0.1:18473"
    platform.release.name = "renamed-api"
    monkeypatch.delenv("METATABLES_API_URL")
    assert endpoint.resolve_api_endpoint().deployment_name == "renamed-api"
    platform.release.name = "another-api"
    endpoint.reset_api_endpoint()
    assert endpoint.resolve_api_endpoint().deployment_name == "another-api"
    assert [kw['name'] for name, kw in platform.calls if name == 'lookup'] == ['research-api', 'renamed-api', 'another-api']


def test_operation_is_pinned_but_next_operation_observes_override(platform, monkeypatch):
    with endpoint.api_endpoint_scope():
        assert endpoint.get_api_url() == "https://release.test/api"
        monkeypatch.setenv("METATABLES_API_URL", "http://127.0.0.1:18473")
        endpoint.reset_api_endpoint()
        assert DataSource.get_object_url() == "https://release.test/api/data-sources"
    assert endpoint.get_api_url() == "http://127.0.0.1:18473"


def test_ready_url_does_not_cache_runtime_state_or_expired_credentials(platform, monkeypatch):
    from mainsequence.client import Secret
    from mainsequence.client.utils import make_request
    from requests import Response
    from requests.adapters import HTTPAdapter

    platform_headers = dict(Secret.build_session().headers)
    target = endpoint.resolve_api_endpoint()
    assert not hasattr(target, "token") and not hasattr(target, "data_source")
    session = MetaTable.build_session()
    assert session is not Secret.build_session()
    sent = []

    def reject(adapter, request, **kwargs):
        sent.append(request.headers["Authorization"])
        platform.access.access["token"] = "renewed-release-credential"
        response = Response()
        response.status_code, response.url, response.request = 401, request.url, request
        response._content, response._content_consumed = b"{}", True
        return response

    monkeypatch.setattr(HTTPAdapter, "send", reject)
    response = make_request(s=session, loaders=MetaTable.LOADERS, r_type="GET", url=target.url + "/meta-tables/")
    assert response.status_code == 401
    assert sent == ["Bearer release-credential", "Bearer renewed-release-credential"]
    assert "Authorization" not in session.headers
    assert dict(Secret.build_session().headers) == platform_headers
    assert [name for name, _ in platform.calls] == ["lookup", "access", "access"]


def test_access_cannot_retarget_existing_endpoint(platform, monkeypatch):
    from mainsequence.client import release_runtime_cache
    from requests.adapters import HTTPAdapter

    target = endpoint.resolve_api_endpoint()
    release_runtime_cache.invalidate(target.release_uid)
    monkeypatch.setattr(HTTPAdapter, "send", lambda *a, **kw: pytest.fail("Business request sent"))
    platform.access.access["rpc_url"] = "https://another.test/"
    with pytest.raises(endpoint.ApiResolutionError, match="endpoint changed"):
        MetaTable.build_session().get(target.url + "/meta-tables/")
    assert endpoint.get_api_url() == "https://release.test/api"


def test_unavailable_and_mismatched_release_are_not_cached(platform):
    platform.access.runtime_access.state = "unavailable"
    with pytest.raises(endpoint.ApiResolutionError, match="unavailable"):
        endpoint.get_api_url()
    platform.access.runtime_access.state = "ready"
    platform.access.resource_release_uid = "wrong"
    with pytest.raises(endpoint.ApiResolutionError, match="different deployment"):
        endpoint.get_api_url()


def test_release_that_never_served_is_not_deployed(platform):
    # The deployment workflow creates the release before its first rollout.
    platform.access.runtime_access.state = "unavailable"
    platform.access.routing = SimpleNamespace(state="unavailable", active_revision_uid=None)
    with pytest.raises(endpoint.ApiNotDeployedError, match="not been deployed in this Environment"):
        endpoint.get_api_url()


def _rolling_out(platform, monkeypatch, *, until, waking_until=0):
    # Each answer takes 1.2 s, as on the migration Job of MetaTables #108.
    now, delays = [0.0], []
    def resolve(self, **kwargs):
        platform.calls.append(('access', kwargs))
        now[0] += 1.2
        admission, presence = platform.access.runtime_access, platform.access.runtime_presence
        if now[0] >= until:
            admission.state, admission.retry_after_ms, presence.phase = 'ready', None, 'serving'
        elif now[0] < waking_until:
            admission.state, admission.retry_after_ms, presence.phase = 'waking', 2000, 'redeploying'
        else:
            # The platform's rollout answer carries no retry hint.
            admission.state, admission.retry_after_ms, presence.phase = 'unavailable', None, 'redeploying'
        return platform.access
    def sleep(delay):
        delays.append(delay)
        now[0] += delay
    monkeypatch.setattr(platform.cls, 'resolve_runtime_access', resolve)
    monkeypatch.setattr(endpoint.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(endpoint.time, 'sleep', sleep)
    return now, delays


def test_a_rollout_inside_the_budget_is_waited_for(platform, monkeypatch):
    from metatables.migrations.runner import MIGRATION_DISCOVERY_TIMEOUT

    # Observed: waking for 63 s, then unavailable until the new revision served at 78 s.
    now, delays = _rolling_out(platform, monkeypatch, waking_until=63, until=78)
    with endpoint.api_endpoint_scope(discovery_timeout=MIGRATION_DISCOVERY_TIMEOUT):
        assert endpoint.get_api_url() == 'https://release.test/api'
    assert 78 <= now[0] < 82
    assert set(delays) == {2}


def test_a_rollout_longer_than_the_budget_fails_naming_it(platform, monkeypatch):
    now, _ = _rolling_out(platform, monkeypatch, until=1000)
    with endpoint.api_endpoint_scope(discovery_timeout=30), pytest.raises(endpoint.ApiReadinessTimeout,
                       match=r'timeout \(30 s; last state: unavailable \(redeploying\)\)'):
        endpoint.get_api_url()
    assert now[0] < 40


@pytest.mark.parametrize('phase', ['failed', 'not_deployed'])
def test_unavailable_outside_a_rollout_fails_at_once(platform, phase):
    platform.access.runtime_access.state = 'unavailable'
    platform.access.runtime_access.notice = SimpleNamespace(message='The deployed runtime could not start.')
    platform.access.runtime_presence.phase = phase
    with pytest.raises(endpoint.ApiResolutionError,
                       match=rf'unavailable \({phase}\): The deployed runtime could not start\. Check'):
        endpoint.get_api_url()
    assert [name for name, _ in platform.calls] == ['lookup', 'access']


def test_waking_respects_retry_hint_and_does_not_repeat_name_lookup(platform, monkeypatch):
    platform.access.runtime_access.state = 'waking'
    platform.access.runtime_access.retry_after_ms = 500
    delays = []
    def ready_after_sleep(delay):
        delays.append(delay)
        platform.access.runtime_access.state = 'ready'
    monkeypatch.setattr(endpoint.time, 'sleep', ready_after_sleep)
    assert endpoint.get_api_url() == 'https://release.test/api'
    assert delays == [0.5]
    assert [name for name, _ in platform.calls] == ['lookup', 'access', 'access']


def test_starting_runtime_has_bounded_timeout(platform, monkeypatch):
    from mainsequence.client import request_deadline

    from metatables import ApiStartingError

    now = _waking_until(platform, monkeypatch, ready_at=100)
    with request_deadline(8), pytest.raises(ApiStartingError) as error:
        endpoint.get_api_url()
    assert error.value.code == "dependency_starting"
    assert error.value.dispatched is False
    assert error.value.retry_after_ms == 2000
    assert error.value.phase == "starting"
    assert "last state: waking" in str(error.value)
    timeouts = [kw['timeout'] for name, kw in platform.calls if name == 'access']
    assert timeouts == pytest.approx([7.2, 2.2])
    assert now[0] <= 8


def test_timed_out_request_is_one_failed_attempt(platform, monkeypatch):
    from mainsequence.client.exceptions import TransportError

    now = [0.0]
    answers = iter([TransportError('Read timed out.'), platform.access])

    def resolve(self, **kwargs):
        platform.calls.append(('access', kwargs))
        now[0] += 1
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(platform.cls, 'resolve_runtime_access', resolve)
    monkeypatch.setattr(endpoint.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(endpoint.time, 'sleep', lambda delay: now.__setitem__(0, now[0] + delay))
    assert endpoint.get_api_url() == 'https://release.test/api'
    assert [name for name, _ in platform.calls] == ['lookup', 'access', 'access']


def test_failed_attempts_stop_at_the_discovery_deadline(platform, monkeypatch):
    from mainsequence.client.exceptions import TransportError

    now = [0.0]

    def resolve(self, **kwargs):
        platform.calls.append(('access', kwargs))
        now[0] += kwargs["timeout"]
        raise TransportError("Read timed out.")

    monkeypatch.setattr(platform.cls, 'resolve_runtime_access', resolve)
    monkeypatch.setattr(endpoint.time, 'monotonic', lambda: now[0])
    with endpoint.api_endpoint_scope(discovery_timeout=5), pytest.raises(endpoint.ApiReadinessTimeout) as failure:
        endpoint.get_api_url()
    assert isinstance(failure.value.__cause__, TransportError)
    assert failure.value.code == "dependency_checking"
    assert not isinstance(failure.value, endpoint.ApiStartingError)
    assert [name for name, _ in platform.calls] == ['lookup', 'access']
    assert now[0] == 5


def _waking_until(platform, monkeypatch, ready_at):
    # The platform answers in 3 s with its 2 s retry hint (MetaTables #55).
    now = [0.0]
    def resolve(self, **kwargs):
        platform.calls.append(('access', kwargs))
        now[0] += min(3, kwargs["timeout"])
        platform.access.runtime_access.state = 'ready' if now[0] >= ready_at else 'waking'
        return platform.access
    def sleep(delay):
        now[0] += delay
    platform.access.runtime_access.retry_after_ms = 2000
    platform.access.runtime_presence.phase = 'starting'
    monkeypatch.setattr(platform.cls, 'resolve_runtime_access', resolve)
    monkeypatch.setattr(endpoint.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(endpoint.time, 'sleep', sleep)
    return now


def test_migration_waits_for_a_slow_wake_inside_an_enclosing_scope(platform, monkeypatch):
    from metatables.migrations.runner import MIGRATION_DISCOVERY_TIMEOUT

    # Observed: the platform reported the API serving 107 s after the wake.
    _waking_until(platform, monkeypatch, ready_at=107)
    # The CLI opens its own scope around the migration's scope.
    with endpoint.api_endpoint_scope():
        with endpoint.api_endpoint_scope(discovery_timeout=MIGRATION_DISCOVERY_TIMEOUT):
            assert endpoint.get_api_url() == 'https://release.test/api'
        # The pinned endpoint outlives the migration's budget.
        assert endpoint.get_api_url() == 'https://release.test/api'


def test_ordinary_operations_wait_out_a_cold_start(platform, monkeypatch):
    now = _waking_until(platform, monkeypatch, ready_at=107)
    sent = _api_answers(monkeypatch, lambda method, path: (200, {"rows": [{"price": 7}]}))
    prices = MetaTable(uid="prices-uid", management_mode="platform_managed", physical_table_name="prices")
    assert prices.read_rows(columns=["price"])["rows"] == [{"price": 7}]
    assert sent == ["POST /api/meta-tables/prices-uid/read/"]
    assert 107 <= now[0] <= 110


@pytest.mark.parametrize("caller_seconds", [2, 8])
def test_hosted_read_shares_the_caller_deadline_without_a_preflight(platform, monkeypatch, caller_seconds):
    from mainsequence.client import request_deadline
    from requests import Response
    from requests.adapters import HTTPAdapter

    from metatables import ApiStartingError

    prices = MetaTable(uid="prices-uid", management_mode="platform_managed", physical_table_name="prices")
    now, _ = _rolling_out(platform, monkeypatch, until=3, waking_until=3)
    sent = []

    def send(adapter, request, **kwargs):
        assert platform.access.runtime_access.can_request
        sent.append((request.method, request.url))
        assert 0 < int(request.headers["Mainsequence-Request-Timeout-Ms"]) <= (caller_seconds - now[0]) * 1000
        answer = Response()
        answer.status_code, answer.url, answer.request = 200, request.url, request
        answer._content, answer._content_consumed = b'{"rows":[{"symbol":"A","price":3}]}', True
        return answer

    monkeypatch.setattr(HTTPAdapter, "send", send)
    with request_deadline(caller_seconds):
        if caller_seconds == 2:
            with pytest.raises(ApiStartingError):
                prices.read_rows(columns=["symbol", "price"], limit=100)
            assert sent == []
        else:
            page = prices.read_rows(columns=["symbol", "price"], limit=100)
            assert page["rows"] == [{"symbol": "A", "price": 3}]
            assert sent == [("POST", "https://release.test/api/meta-tables/prices-uid/read/")]
    assert now[0] <= caller_seconds


@pytest.mark.parametrize("channel", ["catalog", "transfer"])
def test_second_wake_with_same_endpoint_and_valid_token(platform, monkeypatch, channel):
    from mainsequence.client import request_deadline
    from mainsequence.client.utils import make_request
    from requests import Response
    from requests.adapters import HTTPAdapter

    from metatables.client.transport import data_request

    now = [0.0]
    monkeypatch.setattr(endpoint.time, "monotonic", lambda: now[0])
    platform.access.access["expires_at"] = "2099-01-01T00:00:00Z"
    target = endpoint.resolve_api_endpoint()
    session = MetaTable.build_session()
    sent = []

    def send(adapter, request, **kwargs):
        assert platform.access.runtime_access.can_request
        sent.append((request.headers["Authorization"], int(request.headers["Mainsequence-Request-Timeout-Ms"])))
        answer = Response()
        answer.status_code, answer.url, answer.request = 200, request.url, request
        answer._content, answer._content_consumed = b"{}", True
        return answer

    def wake(delay):
        assert len(sent) == 1
        now[0] += delay
        platform.access.runtime_access.state = "ready"
        platform.access.access["token"] = "fresh-token"

    monkeypatch.setattr(HTTPAdapter, "send", send)
    monkeypatch.setattr(endpoint.time, "sleep", wake)
    request = make_request if channel == "catalog" else data_request
    options = dict(s=session, loaders=MetaTable.LOADERS, r_type="POST", url=target.url + "/meta-tables/")
    assert request(**options).status_code == 200
    now[0] += 360
    platform.access.runtime_access.state = "waking"
    platform.access.runtime_access.retry_after_ms = 2000
    with request_deadline(10):
        assert request(**options).status_code == 200
    assert [h for h, _ in sent] == ["Bearer release-credential", "Bearer fresh-token"]
    assert 0 < sent[-1][1] <= 7000
    assert "Authorization" not in session.headers
    assert endpoint.resolve_api_endpoint() is target
    assert [name for name, _ in platform.calls] == ["lookup", "access", "access", "access"]


def test_wake_timeout_does_not_dispatch_or_claim_a_write_was_sent(platform, monkeypatch):
    from mainsequence.client import release_runtime_cache, request_deadline
    from requests.adapters import HTTPAdapter

    from metatables.client.transport import data_request

    target = endpoint.resolve_api_endpoint()
    release_runtime_cache.invalidate(target.release_uid)
    monkeypatch.setattr(HTTPAdapter, "send", lambda *a, **kw: pytest.fail("Business request sent"))
    now = _waking_until(platform, monkeypatch, ready_at=100)
    with request_deadline(5), pytest.raises(endpoint.ApiStartingError) as error:
        data_request(s=MetaTable.build_session(), loaders=MetaTable.LOADERS,
                     r_type="POST", url=target.url + "/meta-tables/")
    assert error.value.dispatched is False
    assert now[0] < 5


def test_ambiguous_write_after_wake_is_never_replayed(platform, monkeypatch):
    import requests

    from metatables import TransferOutcomeUnknown
    from metatables.client.transport import data_request

    sent = []
    _waking_until(platform, monkeypatch, ready_at=8)
    target = endpoint.resolve_api_endpoint()

    def lost(adapter, request, **kwargs):
        sent.append(request.method)
        raise requests.Timeout("Lost acknowledgement")

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", lost)
    with pytest.raises(TransferOutcomeUnknown) as error:
        data_request(s=MetaTable.build_session(), loaders=MetaTable.LOADERS, r_type="POST",
                     url=target.url + "/meta-tables/", operation_id="one")
    assert error.value.operation_id == "one"
    assert sent == ["POST"]


def test_short_waiter_does_not_cancel_shared_discovery(platform, monkeypatch):
    from mainsequence.client import request_deadline

    started, proceed = threading.Event(), threading.Event()
    discover = endpoint._discover

    def blocked(*args):
        started.set()
        assert proceed.wait(5)
        return discover(*args)

    monkeypatch.setattr(endpoint, "_discover", blocked)
    with ThreadPoolExecutor(max_workers=1) as pool:
        owner = pool.submit(endpoint.get_api_url)
        assert started.wait(5)
        try:
            with request_deadline(0.05), pytest.raises(endpoint.ApiReadinessTimeout):
                endpoint.get_api_url()
        finally:
            proceed.set()
        assert owner.result() == endpoint.get_api_url()
    assert [name for name, _ in platform.calls] == ["lookup", "access"]


def test_temporary_evidence_gap_uses_platform_retry_hint(platform, monkeypatch):
    platform.access.runtime_access.state = "unavailable"
    platform.access.runtime_access.retry_after_ms = 350
    platform.access.runtime_presence.phase = "observing"

    def observe(delay):
        assert delay == 0.35
        platform.access.runtime_access.state = "ready"

    monkeypatch.setattr(endpoint.time, "sleep", observe)
    assert endpoint.get_api_url() == "https://release.test/api"
    assert [name for name, _ in platform.calls] == ["lookup", "access", "access"]


def test_credential_refresh_honors_the_shorter_outer_budget(platform, monkeypatch):
    from mainsequence.client import release_runtime_cache

    from metatables.migrations.runner import MIGRATION_DISCOVERY_TIMEOUT

    with endpoint.api_endpoint_scope(discovery_timeout=30), endpoint.api_endpoint_scope(discovery_timeout=MIGRATION_DISCOVERY_TIMEOUT):
        target = endpoint.resolve_api_endpoint()
        release_runtime_cache.invalidate(target.release_uid)
        now = _waking_until(platform, monkeypatch, ready_at=1000)
        with pytest.raises(endpoint.ApiStartingError, match='30 s') as error:
            MetaTable.build_session().get(target.url + "/meta-tables/")
    assert error.value.retry_after_ms == 2000
    assert now[0] < 60


def test_hosted_runtime_descriptor_is_kept_per_endpoint_until_refreshed(platform, monkeypatch):
    from mainsequence.client import utils
    from requests import Response

    from metatables.client.runtime_context import get_runtime_context

    sources = iter(['first-source', 'second-source', 'third-source'])
    urls = []
    def request(**kwargs):
        urls.append(kwargs['url'])
        result = Response()
        result.status_code = 200
        result._content = json.dumps({
            'git_source': None, 'dialect': 'postgresql', 'paramstyle': 'pyformat',
            'data_source': {'uid': next(sources)}, 'default_schema': 'public',
        }).encode()
        return result
    monkeypatch.setattr(utils, 'make_request', request)
    assert get_runtime_context().data_source['uid'] == 'first-source'
    assert get_runtime_context().data_source['uid'] == 'first-source'
    assert get_runtime_context(refresh=True).data_source['uid'] == 'second-source'
    assert get_runtime_context().data_source['uid'] == 'second-source'
    # A reset endpoint is a new endpoint: its descriptor is asked for again.
    endpoint.reset_api_endpoint()
    assert get_runtime_context().data_source['uid'] == 'third-source'
    assert urls == ['https://release.test/api/runtime-context/'] * 3
    assert [name for name, _ in platform.calls] == ['lookup', 'access'] * 2


def _api_answers(monkeypatch, answer):
    """Answer every request of the MetaTables client at the transport adapter.

    Session hooks still run, as they do for real responses. ``answer(method, path)``
    returns (status, body).
    """
    from urllib.parse import urlsplit

    from requests import Response
    from requests.adapters import HTTPAdapter

    sent = []

    def send(adapter, request, **kwargs):
        path = urlsplit(request.url).path
        sent.append(f"{request.method} {path}")
        status, body = answer(request.method, path)
        response = Response()
        response.status_code, response.url, response.request = status, request.url, request
        response.headers["Content-Type"] = "application/json"
        response._content, response._content_consumed = json.dumps(body).encode(), True
        return response

    monkeypatch.setattr(HTTPAdapter, "send", send)
    return sent


DESCRIPTOR = {
    'git_source': None, 'dialect': 'postgresql', 'paramstyle': 'pyformat', 'default_schema': 'public',
    'data_source': {'uid': '00000000-0000-0000-0000-000000000009'},
    'transfer_limits': {'version': 1, 'max_chunk_rows': 250},
}
ROWS = {"ok": True, "operation": "select", "rows": [], "row_count": 0,
        "pagination": {"has_more": False, "next_offset": None}}


def test_a_hosted_row_operation_is_one_request_after_the_first(platform, monkeypatch):
    # The descriptor is kept per endpoint; an answer that can mean the runtime
    # changed drops it, and the next operation asks again (MetaTables #106).
    from mainsequence.client.exceptions import ConflictError
    from sqlalchemy import Integer, column, select, table

    from metatables.client.transport import effective_transfer_limits
    from metatables.compiled_sql.v1 import compile_sqlalchemy_statement

    statuses = [200, 200, 409, 200]
    sent = _api_answers(monkeypatch, lambda method, path: (
        (200, DESCRIPTOR) if path.endswith('/runtime-context/') else (statuses.pop(0), ROWS)))
    relation = table('demo', column('uid', Integer))

    def row_operation():
        return MetaTable.execute_operation(compile_sqlalchemy_statement(
            select(relation).where(relation.c.uid == 7), operation='select'))

    context, operation = 'GET /api/runtime-context/', 'POST /api/meta-tables/execute-operation/'
    row_operation()
    row_operation()
    assert effective_transfer_limits().max_chunk_rows == 250
    assert sent == [context, operation, operation]
    with pytest.raises(ConflictError):
        row_operation()
    row_operation()
    assert sent == [context, operation, operation, operation, context, operation]


@pytest.mark.parametrize("status", [409, 413, 422, 503])
def test_any_answer_that_can_mean_a_runtime_change_drops_the_descriptor(platform, monkeypatch, status):
    from metatables.client.runtime_context import get_runtime_context

    answers = {'/api/meta-tables/': status}
    sent = _api_answers(monkeypatch, lambda method, path: (
        (200, DESCRIPTOR) if path.endswith('/runtime-context/') else (answers[path], {"detail": "changed"})))
    get_runtime_context()
    MetaTable.build_session().get(MetaTable.get_object_url() + '/')  # a catalog call sees it too
    get_runtime_context()
    assert sent.count('GET /api/runtime-context/') == 2


def test_a_loopback_development_api_is_kept_until_it_refuses(monkeypatch):
    # Settings, a branch switch or a local reset change the runtime at the same
    # address; the API refuses the stale descriptor and the next operation asks.
    from metatables.client.runtime_context import get_runtime_context

    monkeypatch.setenv('METATABLES_API_URL', 'http://127.0.0.1:18473')
    monkeypatch.setenv('METATABLES_LOCAL_TOKEN', 't' * 48)
    sent = _api_answers(monkeypatch, lambda method, path: (
        (200, DESCRIPTOR) if path == '/runtime-context/' else (409, {"detail": "changed"})))
    get_runtime_context()
    get_runtime_context()
    assert sent == ['GET /runtime-context/']
    MetaTable.build_session().get(MetaTable.get_object_url() + '/')
    get_runtime_context()
    assert sent.count('GET /runtime-context/') == 2


def test_compiler_discovers_the_environment_api_and_its_source_without_configuration(platform, monkeypatch):
    from mainsequence.client import utils
    from requests import Response
    from sqlalchemy import Integer, column, select, table

    from metatables.compiled_sql.v1 import compile_sqlalchemy_statement

    urls = []
    def request(**kwargs):
        urls.append(kwargs['url'])
        result = Response()
        result.status_code = 200
        result._content = json.dumps({
            'git_source': None, 'dialect': 'postgresql', 'paramstyle': 'pyformat',
            'data_source': {'uid': '00000000-0000-0000-0000-000000000009'}, 'default_schema': 'public',
        }).encode()
        return result
    monkeypatch.setattr(utils, 'make_request', request)
    result = compile_sqlalchemy_statement(select(table('demo', column('uid', Integer))), operation='select')
    assert result.data_source_uid == '00000000-0000-0000-0000-000000000009'
    assert result.dialect == 'postgresql'
    assert urls == ['https://release.test/api/runtime-context/']
    assert [name for name, _ in platform.calls] == ['lookup', 'access']


def test_migration_cleanup_keeps_original_api_after_config_changes(monkeypatch):
    from uuid import uuid4

    from requests import Response

    from metatables.models import base
    from metatables.models.payloads import MetaTableMigrationConnection

    monkeypatch.setenv('METATABLES_API_URL', 'http://127.0.0.1:18500')
    connection = MetaTableMigrationConnection(ok=True, data_source_uid='source', dialect='postgresql',
        credential_kind='role', uri='postgresql://localhost/test', runtime_lease_uid=uuid4())
    connection._api_endpoint = endpoint.resolve_api_endpoint()
    monkeypatch.setenv('METATABLES_API_URL', 'http://127.0.0.1:18501')
    calls = []
    def request(**kwargs):
        calls.append(kwargs['url'])
        result = Response()
        result.status_code = 200
        return result
    monkeypatch.setattr(base, 'data_request', request)
    connection.close()
    assert calls[0].startswith('http://127.0.0.1:18500/runtime-migrations/')
    assert endpoint.get_api_url() == 'http://127.0.0.1:18501'
    assert connection.runtime_lease_uid is None
    assert '_api_endpoint' not in connection.model_dump()


@pytest.fixture
def release_answers(monkeypatch):
    """The release's answers, in order; every other request answers 200 (MetaTables #169)."""
    import io

    import requests

    from metatables.models.base import _MetaTablesBaseObjectOrm

    monkeypatch.setenv('METATABLES_API_URL', 'http://127.0.0.1:18500')
    monkeypatch.setattr('metatables.client.transport.time.sleep', lambda _: None)
    # No sign-in: the test must not read the developer's saved session.
    monkeypatch.setattr(_MetaTablesBaseObjectOrm, 'LOADERS', None)
    answers, sent = [], []
    def request(self, method, url, **kwargs):
        release = '/runtime-migrations/' in url
        if release:
            sent.append(method)
        response = requests.Response()
        response.status_code = answers.pop(0) if release and answers else 200
        response.raw, response.url = io.BytesIO(b'{"ok": true}'), url
        return response
    monkeypatch.setattr(requests.Session, 'request', request)
    return answers, sent


def _held_connection():
    from uuid import uuid4

    from metatables.models.payloads import MetaTableMigrationConnection

    connection = MetaTableMigrationConnection(ok=True, data_source_uid='source', dialect='postgresql',
        credential_kind='role', uri='postgresql://localhost/test', runtime_lease_uid=uuid4())
    connection._api_endpoint = endpoint.resolve_api_endpoint()
    return connection


def test_a_transient_answer_to_the_migration_release_is_retried(release_answers):
    # The release was sent once, so one 503 failed a migration that had committed.
    answers, sent = release_answers
    answers.extend([503, 200])
    connection = _held_connection()
    connection.close()
    assert sent == ['POST', 'POST']
    assert connection.runtime_lease_uid is None


def test_a_release_that_keeps_failing_never_fails_the_migration(release_answers, caplog):
    from metatables.client.transfer import TransferRetryExhausted

    answers, sent = release_answers
    answers.extend([503] * 9)
    connection = _held_connection()
    with caplog.at_level('WARNING', logger='metatables.models.payloads'), connection:
        pass
    assert sent == ['POST'] * 3
    assert connection.runtime_lease_uid is not None
    assert 'Could not release migration runtime hold' in caplog.text
    # A migration that failed reports its own error, not the release's.
    with pytest.raises(RuntimeError, match='upgrade failed'), connection:
        raise RuntimeError('upgrade failed')
    # Releasing directly still says it failed.
    with pytest.raises(TransferRetryExhausted):
        connection.close()


def test_inherited_sdk_detail_actions_pin_the_metatables_target(monkeypatch):
    from uuid import uuid4

    from mainsequence.client import base
    from requests import Response

    monkeypatch.setenv('METATABLES_API_URL', 'http://127.0.0.1:18500')
    original = MetaTable.get_action_url
    def select_then_reconfigure(self, action):
        url = original(self, action)
        monkeypatch.setenv('METATABLES_API_URL', 'http://127.0.0.1:18501')
        return url
    monkeypatch.setattr(MetaTable, 'get_action_url', select_then_reconfigure)
    def request(**kwargs):
        assert kwargs['url'].startswith('http://127.0.0.1:18500/')
        assert endpoint.get_api_url() == 'http://127.0.0.1:18500'
        result = Response()
        result.status_code = 200
        result._content = b'{}'
        return result
    monkeypatch.setattr(base, 'make_request', request)
    table = TimeIndexMetaTable.model_construct(uid=str(uuid4()))
    table._request_detail_action(r_type='POST', action_name='add-label')
    assert endpoint.get_api_url() == 'http://127.0.0.1:18501'


@pytest.mark.parametrize('bad', ['{}', 'resources: []', workflow('one') + workflow('two').split('resources:')[1], workflow('one').replace('true', 'false')])
def test_missing_or_ambiguous_workflow_target_fails_before_sdk_lookup(platform, monkeypatch, bad):
    monkeypatch.setattr(endpoint, '_workflow_text', lambda: bad)
    with pytest.raises(endpoint.ApiResolutionError, match='exactly one automatic'):
        endpoint.get_api_url()
    assert platform.calls == []


def test_fork_discards_inherited_cache_and_scope(platform):
    if not hasattr(os, "fork"):
        pytest.skip("fork unavailable")
    with endpoint.api_endpoint_scope():
        endpoint.get_api_url()
        read, write = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                os.close(read)
                platform.calls.clear()
                endpoint.get_api_url()
                os.write(write, json.dumps([name for name, _ in platform.calls]).encode())
                os._exit(0)
            except BaseException:
                os._exit(1)
        os.close(write)
        result = os.read(read, 1024)
        os.close(read)
        _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0
    assert json.loads(result) == ["lookup", "access"]


@pytest.mark.parametrize('label', ['DailyReturns', 'RollingVolatility'])
def test_example_launches_have_explicit_local_and_automatic_hosted_targets(label):
    project = Path(__file__).resolve().parents[2]
    launches = json.loads((project / '.vscode/launch.json').read_text())["configurations"]
    local = next(row for row in launches if row['name'] == f'MetaTables Examples: Local API - {label} root')
    hosted = next(row for row in launches if row['name'] == f'MetaTables Examples: Hosted deployment - {label} root')
    assert '--development-client' in local['args']
    assert '--development-client' not in hosted['args']
    assert hosted['env']['METATABLES_API_URL'] == hosted['env']['METATABLES_LOCAL_TOKEN'] == ''
    assert local['module'] == hosted['module'] == 'metatables.examples.tutorial'
