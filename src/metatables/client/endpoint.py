"""Resolve the Environment's API deployment or a local development URL."""

from __future__ import annotations

import inspect
import os
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from importlib.resources import files
from ipaddress import ip_address
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

import yaml


class ApiResolutionError(RuntimeError):
    """The configured MetaTables API could not be selected unambiguously."""


class ApiNotDeployedError(ApiResolutionError):
    """No MetaTables API deployment exists yet in the caller's Environment."""


@dataclass(frozen=True)
class ApiEndpoint:
    url: str
    release_uid: str | None = None
    deployment_name: str | None = None
    generation: int = 0


# How long discovery waits for a waking or redeploying deployment, unless an
# operation such as a migration allows longer (MetaTables #55, #108).
DISCOVERY_TIMEOUT = 30.0


@dataclass
class _Operation:
    endpoint: ApiEndpoint | None = None
    discovery_timeout: float = DISCOVERY_TIMEOUT


_operation: ContextVar[_Operation | None] = ContextVar("metatables_api_operation", default=None)
_lock = threading.RLock()
_key: tuple[str, ...] | None = None
_pending: Future | None = None
_generation = 0


def _after_fork():
    global _lock, _key, _pending, _generation
    _lock = threading.RLock()
    _key = _pending = None
    _generation += 1
    _operation.set(None)


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def reset_api_endpoint() -> None:
    """Discard discovery for the next operation, without retargeting active work."""
    global _key, _pending, _generation
    with _lock:
        _key = _pending = None
        _generation += 1


def _validate_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme in {"http", "https"} and parsed.hostname
            and parsed.port != 0 and parsed.username is None and parsed.password is None
            and not parsed.query and not parsed.fragment
            and not any(character.isspace() or ord(character) < 32 for character in value)
            and "\\" not in value
        )
    except ValueError:
        valid = False
    if not valid:
        raise ApiResolutionError("MetaTables API URL must be an absolute HTTP(S) URL without credentials, query or fragment.")
    return value.rstrip("/")


def _local_url(value: str) -> str:
    url = _validate_url(value)
    hostname = urlsplit(url).hostname
    try:
        loopback = hostname == "localhost" or ip_address(hostname).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise ApiResolutionError(
            "METATABLES_API_URL is only for a loopback development API. "
            "Unset it to discover the hosted deployment in the current Environment."
        )
    return url


def _workflow_text() -> str:
    # Resolve our own source tree, never the consuming application's cwd.
    module = Path(__file__).resolve()
    if module.parents[2].name == "src":
        source = module.parents[3] / ".mainsequence/workflows/metatables-api.yaml"
        if source.is_file():
            return source.read_text(encoding="utf-8")
    try:
        return files("metatables").joinpath("_api_workflow.yaml").read_text(encoding="utf-8")
    except OSError as exc:
        raise ApiResolutionError("The installed MetaTables package is missing its API deployment workflow. Reinstall it.") from exc


def deployment_name() -> str:
    """Read the release name implied by this package's automatic API workflow."""
    try:
        workflow = yaml.safe_load(_workflow_text())
        resources = workflow["resources"]
        if workflow["api_version"] != "3.0.0" or not isinstance(resources, list):
            raise ValueError
        targets = [row for row in resources if row.get("kind") == "fastapi"]
        if len(targets) != 1:
            raise ValueError
        spec = targets[0]["spec"]
        raw_path = spec["source_path"]
        path = PurePosixPath(raw_path)
        if (spec.get("automatic_deployment") is not True or path.is_absolute()
                or ".." in path.parts or "\\" in raw_path or path.parts[0] != "api"
                or len(path.parts) < 3 or path.name != "main.py"):
            raise ValueError
        # FastAPI workflow source_path selects an API directory; its directory
        # name is the public release name (the workflow key is not that name).
        return path.parent.name
    except (KeyError, TypeError, AttributeError, IndexError, ValueError, yaml.YAMLError) as exc:
        raise ApiResolutionError("MetaTables requires exactly one automatic FastAPI target with an api/<name>/main.py source_path in its deployment workflow.") from exc


# Each runtime-access request gets the full time the platform may need to
# answer (12 s was observed while a runtime woke); the discovery budget only
# decides whether another request is sent, never how long one may take.
_RUNTIME_ACCESS_REQUEST_TIMEOUT = 20.0
_FAILED_ATTEMPT_DELAY = 1.0
# While a new revision rolls out, the platform can answer unavailable although
# the active revision keeps serving (MetaTables #108). That answer carries no
# retry hint; ask again after the 2 s the platform gives a waking runtime.
_REDEPLOYING_RETRY_DELAY = 2.0


def _release_access(release, *, timeout: float = DISCOVERY_TIMEOUT):
    from mainsequence.client.exceptions import TransportError

    deadline = time.monotonic() + timeout
    failure = None
    last_state = "no answer"
    while True:
        if time.monotonic() >= deadline:
            raise ApiResolutionError(
                "MetaTables deployment did not become available before the discovery timeout "
                f"({timeout:g} s; last state: {last_state}).") from failure
        try:
            result = release.resolve_runtime_access(timeout=_RUNTIME_ACCESS_REQUEST_TIMEOUT)
        except TransportError as exc:
            # The SDK sends the POST once and reports a timeout or an unreachable
            # platform here; that is one failed attempt within the budget.
            failure, last_state = exc, type(exc).__name__
            time.sleep(min(_FAILED_ATTEMPT_DELAY, max(0, deadline - time.monotonic())))
            continue
        if str(result.resource_release_uid) != str(release.uid) or result.release_kind != "fastapi":
            raise ApiResolutionError("SDK runtime access returned a different deployment target.")
        admission, presence = result.runtime_access, result.runtime_presence
        if admission.state == "ready" and admission.can_request and result.routing.state == "routable":
            access = result.access
            if not isinstance(access, dict) or not isinstance(access.get("rpc_url"), str):
                raise ApiResolutionError("MetaTables deployment returned no usable API endpoint.")
            _validate_url(access["rpc_url"])
            return access
        if admission.state == "waking":
            delay = (admission.retry_after_ms or 250) / 1000
        elif result.routing.active_revision_uid is None:
            # The deployment workflow creates the release before its first
            # rollout; a release that never served has no API to call yet.
            raise ApiNotDeployedError(
                "The MetaTables API has not been deployed in this Environment yet.")
        elif admission.state == "unavailable" and presence.phase == "redeploying":
            # A rollout is temporary: wait for it within the same budget (#108).
            # A target revision that failed reads "failed" and fails at once.
            delay = (admission.retry_after_ms or 0) / 1000 or _REDEPLOYING_RETRY_DELAY
        else:
            reason = admission.notice.message if admission.notice is not None else presence.detail
            raise ApiResolutionError(
                f"MetaTables deployment is unavailable ({presence.phase}): {reason.strip()} "
                "Check its deployment status.")
        last_state = f"{admission.state} ({presence.phase})"
        time.sleep(min(max(0.05, delay), max(0, deadline - time.monotonic())))


def _discover(generation: int, environment_uid: str, discovery_timeout: float) -> ApiEndpoint:
    from mainsequence.client import CodeRepositoryBranch, ResourceRelease

    name = deployment_name()
    if "name" not in (ResourceRelease.FILTERSET_FIELDS or {}):
        raise ApiResolutionError("Install a compatible SDK with the exact-name ResourceRelease filter.")
    # The API can belong to another repository. Resolve each candidate's owning
    # Environment through public SDK metadata before selecting any release.
    candidates = ResourceRelease.filter_admin(name=name, release_kind="fastapi", timeout=30)
    for release in candidates:
        if (release.name != name or release.release_kind != "fastapi" or not release.uid
                or not release.code_repository_branch_uid):
            raise ApiResolutionError("SDK discovery returned invalid API deployment ownership metadata.")
    branch_uids = sorted({release.code_repository_branch_uid for release in candidates})
    environments = {}
    # Bound each metadata request and read shared owners only once per discovery.
    for start in range(0, len(branch_uids), 100):
        batch = branch_uids[start:start + 100]
        for branch in CodeRepositoryBranch.filter(uid__in=batch, timeout=30):
            if branch.uid not in batch or branch.uid in environments:
                raise ApiResolutionError("SDK discovery returned unexpected API deployment ownership metadata.")
            environments[branch.uid] = branch.organization_environment_uid
        if any(uid not in environments for uid in batch):
            raise ApiResolutionError("Cannot verify the Environment of every visible API deployment; check branch metadata access.")
    matches = [release for release in candidates
               if environments[release.code_repository_branch_uid] == environment_uid]
    if not matches:
        raise ApiNotDeployedError(f"No visible FastAPI deployment named {name!r} in Environment {environment_uid!r}. Apply the API workflow in that Environment.")
    if len(matches) != 1:
        raise ApiResolutionError(f"More than one visible FastAPI deployment named {name!r} in Environment {environment_uid!r}; remove duplicate deployments in that Environment.")
    release = matches[0]
    access = _release_access(release, timeout=discovery_timeout)
    # Access tokens and admission state are deliberately excluded from this cache.
    endpoint = ApiEndpoint(_validate_url(access["rpc_url"]), str(release.uid), name, generation)
    from metatables.client.transport import remember_release_access
    remember_release_access(endpoint, access)
    return endpoint


def resolve_api_endpoint() -> ApiEndpoint:
    """Resolve once per platform/Environment, or select a loopback development API."""
    global _key, _pending, _generation
    operation = _operation.get()
    if operation is not None and operation.endpoint is not None:
        return operation.endpoint
    explicit = os.environ.get("METATABLES_API_URL", "").strip()
    if explicit:
        explicit = _local_url(explicit)
        selected_key = ("explicit", explicit)
    else:
        from mainsequence.client import ResourceRelease
        from mainsequence.code_repository_context import resolve_organization_environment_uid

        environment_uid = resolve_organization_environment_uid("MetaTables API discovery")
        selected_key = ("automatic", ResourceRelease.get_object_url(), environment_uid)
    with _lock:
        if _key != selected_key:
            _key, _pending = selected_key, None
            _generation += 1
        owner = _pending is None
        if owner:
            _pending = Future()
        pending, generation = _pending, _generation
    if owner:
        try:
            endpoint = (ApiEndpoint(explicit, generation=generation) if explicit
                        else _discover(generation, environment_uid, discovery_budget()))
        except BaseException as exc:
            pending.set_exception(exc)
            with _lock:
                if _pending is pending:
                    _pending = None
            raise
        else:
            pending.set_result(endpoint)
    endpoint = pending.result()
    if operation is not None:
        operation.endpoint = endpoint
    return endpoint


def get_api_url() -> str:
    return resolve_api_endpoint().url


def discovery_budget() -> float:
    """How long the current operation waits for a waking or restarting API."""
    operation = _operation.get()
    return operation.discovery_timeout if operation is not None else DISCOVERY_TIMEOUT


@contextmanager
def api_endpoint_scope(endpoint: ApiEndpoint | None = None, *, discovery_timeout: float | None = None):
    """Pin the first selected target for a complete request or workflow.

    ``discovery_timeout`` lets this scope wait longer for a waking deployment; a
    nested scope raises the enclosing operation's budget while it runs.
    """
    operation = _operation.get()
    if endpoint is None and operation is not None:
        previous = operation.discovery_timeout
        operation.discovery_timeout = max(previous, discovery_timeout or 0)
        try:
            yield
        finally:
            operation.discovery_timeout = previous
        return
    token = _operation.set(_Operation(endpoint, discovery_timeout or DISCOVERY_TIMEOUT))
    try:
        yield
    finally:
        _operation.reset(token)


def pin_api_endpoint(function):
    if inspect.isgeneratorfunction(function):
        @wraps(function)
        def iterate(*args, **kwargs):
            operation = _operation.get() or _Operation()
            generator = function(*args, **kwargs)
            try:
                while True:
                    token = _operation.set(operation)
                    try:
                        item = next(generator)
                    except StopIteration:
                        return
                    finally:
                        _operation.reset(token)
                    yield item
            finally:
                generator.close()
        return iterate

    @wraps(function)
    def run(*args, **kwargs):
        with api_endpoint_scope():
            return function(*args, **kwargs)
    return run
