"""Resolve the Environment's API deployment or a local development URL."""

from __future__ import annotations

import inspect
import os
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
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


class ApiReadinessTimeout(ApiResolutionError):
    """Admission ran out of time before this MetaTables request was sent."""

    dispatched = False
    code = "dependency_checking"

    def __init__(self, message, *, phase=None, retry_after_ms=None):
        super().__init__(message)
        self.phase = phase
        self.retry_after_ms = retry_after_ms


class ApiStartingError(ApiReadinessTimeout):
    """The platform confirmed a wake, but the caller could not wait for it."""

    code = "dependency_starting"


@dataclass(frozen=True)
class ApiEndpoint:
    url: str
    release_uid: str | None = None
    deployment_name: str | None = None
    generation: int = 0


# Match the SDK's default readiness window. A verified caller or a shorter
# operation can always cut it short.
DISCOVERY_TIMEOUT = 300.0


@dataclass
class _Operation:
    endpoint: ApiEndpoint | None = None
    discovery_timeout: float | None = None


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


def _budget(seconds: float) -> float:
    """Leave a little time for an upstream API to answer its own caller."""
    from mainsequence.client import remaining_request_seconds

    from metatables.contracts.transfer import remaining_seconds

    remaining = remaining_request_seconds()
    if remaining is not None:
        seconds = min(seconds, remaining - min(1.0, max(0, remaining) * 0.1))
    if seconds <= 0:
        raise ApiReadinessTimeout("MetaTables admission deadline elapsed before dispatch.")
    return remaining_seconds(seconds)


def _release_access(release, *, timeout: float, endpoint: ApiEndpoint | None = None):
    """Use the SDK's shared grant, wake and retry policy, including after a second idle period."""
    from mainsequence.client import (
        ReleaseDeadlineTooShortError,
        ReleaseNotDeployedError,
        ReleaseReadinessTimeoutError,
        ReleaseUnavailableError,
        release_runtime_cache,
        request_deadline,
    )
    from mainsequence.client.exceptions import TransportError
    from mainsequence.client.release_calls import wait_for_release

    uid = str(release.uid)
    deadline = time.monotonic() + timeout
    state, phase, hint = None, None, None

    def expired():
        last = f"{state} ({phase})" if state else "no answer"
        error = ApiStartingError if state == "waking" else ApiReadinessTimeout
        return error(
            "MetaTables deployment did not become available before the discovery timeout "
            f"({timeout:g} s; last state: {last}).", phase=phase, retry_after_ms=hint,
        )

    def resolve(seconds):
        nonlocal state, phase, hint
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise expired()
        result = release.resolve_runtime_access(timeout=min(seconds, remaining))
        if str(result.resource_release_uid) != uid or result.release_kind != "fastapi":
            raise ApiResolutionError("SDK runtime access returned a different deployment target.")
        admission = result.runtime_access
        state, phase, hint = admission.state, result.runtime_presence.phase, admission.retry_after_ms
        if admission.can_request:
            if state != "ready" or result.routing.state != "routable":
                raise ApiResolutionError("MetaTables received inconsistent runtime admission.")
            access = result.access
            if not isinstance(access, dict) or not isinstance(access.get("rpc_url"), str):
                raise ApiResolutionError("MetaTables deployment returned no usable API endpoint.")
            _validate_url(access["rpc_url"])
        elif result.routing.active_revision_uid is None:
            raise ApiNotDeployedError("The MetaTables API has not been deployed in this Environment yet.")
        elif hint is None and (state == "waking" or (state == "unavailable" and phase == "redeploying")):
            # Older platforms omit the retry hint during an active rollout (#108).
            hint = 2000
            result = copy(result)
            result.runtime_access = copy(admission)
            result.runtime_access.retry_after_ms = hint
        return result

    # Discovery always verifies a fresh target. Subsequent sends may reuse an
    # unexpired grant only as long as the SDK has recent evidence of service.
    grant = release_runtime_cache.warm_access(uid) if endpoint else None
    if grant is None:
        with release_runtime_cache.starting(uid, timeout):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise expired()
            grant = release_runtime_cache.warm_access(uid) if endpoint else None
            if grant is None:
                try:
                    with request_deadline(remaining):
                        _, grant = wait_for_release(
                            release, ready_timeout=remaining, cache=release_runtime_cache, resolve=resolve,
                        )
                except (ReleaseDeadlineTooShortError, ReleaseReadinessTimeoutError) as exc:
                    raise expired() from exc
                except ReleaseNotDeployedError as exc:
                    raise ApiNotDeployedError("The MetaTables API has not been deployed in this Environment yet.") from exc
                except ReleaseUnavailableError as exc:
                    raise ApiResolutionError(
                        f"MetaTables deployment is unavailable ({phase}): {exc} Check its deployment status."
                    ) from exc
                except TransportError as exc:
                    if time.monotonic() >= deadline:
                        raise expired() from exc
                    raise ApiResolutionError("Could not check MetaTables runtime access.") from exc
    if grant is None:
        raise ApiResolutionError("The SDK returned no usable access credential for the MetaTables release.")
    if endpoint and _validate_url(grant.rpc_url) != endpoint.url:
        release_runtime_cache.invalidate(uid)
        raise ApiResolutionError("The deployment endpoint changed; reset API discovery before starting a new operation.")
    if time.monotonic() >= deadline:
        raise expired()
    return grant


def _discover(generation: int, environment_uid: str, discovery_timeout: float) -> ApiEndpoint:
    from mainsequence.client import CodeRepositoryBranch, ResourceRelease

    deadline = time.monotonic() + discovery_timeout

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise ApiReadinessTimeout("MetaTables discovery timeout before runtime admission.")
        return seconds

    name = deployment_name()
    if "name" not in (ResourceRelease.FILTERSET_FIELDS or {}):
        raise ApiResolutionError("Install a compatible SDK with the exact-name ResourceRelease filter.")
    # The API can belong to another repository. Resolve each candidate's owning
    # Environment through public SDK metadata before selecting any release.
    candidates = ResourceRelease.filter_admin(name=name, release_kind="fastapi", timeout=min(30, remaining()))
    for release in candidates:
        if (release.name != name or release.release_kind != "fastapi" or not release.uid
                or not release.code_repository_branch_uid):
            raise ApiResolutionError("SDK discovery returned invalid API deployment ownership metadata.")
    branch_uids = sorted({release.code_repository_branch_uid for release in candidates})
    environments = {}
    # Bound each metadata request and read shared owners only once per discovery.
    for start in range(0, len(branch_uids), 100):
        batch = branch_uids[start:start + 100]
        for branch in CodeRepositoryBranch.filter(uid__in=batch, timeout=min(30, remaining())):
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
    grant = _release_access(release, timeout=remaining())
    return ApiEndpoint(_validate_url(grant.rpc_url), str(release.uid), name, generation)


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
                        else _discover(generation, environment_uid, _budget(discovery_budget())))
        except BaseException as exc:
            pending.set_exception(exc)
            with _lock:
                if _pending is pending:
                    _pending = None
            raise
        else:
            pending.set_result(endpoint)
    try:
        endpoint = pending.result(timeout=0 if pending.done() else _budget(discovery_budget()))
    except TimeoutError as exc:
        if pending.done() and pending.exception() is exc:
            raise
        raise ApiReadinessTimeout("Timed out waiting for shared MetaTables discovery.") from exc
    if operation is not None:
        operation.endpoint = endpoint
    return endpoint


def get_api_url() -> str:
    return resolve_api_endpoint().url


def discovery_budget(default: float = DISCOVERY_TIMEOUT) -> float:
    """How long the current operation waits for a waking or restarting API."""
    operation = _operation.get()
    return operation.discovery_timeout if operation and operation.discovery_timeout is not None else default


@contextmanager
def api_endpoint_scope(endpoint: ApiEndpoint | None = None, *, discovery_timeout: float | None = None):
    """Pin the first selected target for a complete request or workflow.

    An explicit readiness limit applies to nested operations too. A nested
    operation can shorten that limit but cannot extend it.
    """
    operation = _operation.get()
    if endpoint is None and operation is not None:
        previous = operation.discovery_timeout
        if discovery_timeout is not None:
            operation.discovery_timeout = discovery_timeout if previous is None else min(previous, discovery_timeout)
        try:
            yield
        finally:
            operation.discovery_timeout = previous
        return
    token = _operation.set(_Operation(endpoint, discovery_timeout))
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
