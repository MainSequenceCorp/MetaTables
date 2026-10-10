"""Authenticated application initialization and effective storage settings."""

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.exc import SQLAlchemyError

from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
from metatables.api.app.platform_cache import PlatformCache
from metatables.api.app.runtime import data_source_provider
from metatables.api.app.runtime_control import runtime_instance_id
from metatables.api.backend.integrations.local_workspace import source_descriptor
from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from metatables.runtime_contract import HostedAgent, HostedEnvironment, RuntimeContext

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Runtime"])


def verified_environment(uid: UUID | None) -> HostedEnvironment:
    """Load a verified fact; let failures escape so they cannot enter the cache."""
    if uid is None:
        return HostedEnvironment(uid=None, status="not_configured")
    from mainsequence.client.models_user import OrganizationEnvironment

    environment = OrganizationEnvironment.get_by_uid(str(uid), timeout=30)
    if environment.uid != str(uid):
        raise ValueError("Platform returned a different Environment")
    return HostedEnvironment(uid=str(uid), status="verified", name=environment.name,
        is_production=environment.is_production,
        required_repository_branch=environment.required_repository_branch)


def cached_environment(cache: PlatformCache[UUID, HostedEnvironment], uid: UUID | None) -> HostedEnvironment:
    if uid is None:
        return HostedEnvironment(uid=None, status="not_configured")
    from mainsequence.client.exceptions import ApiError
    from mainsequence.client.utils import DoesNotExist

    try:
        return cache.get(uid, lambda: verified_environment(uid))
    except ApiError as exc:
        logger.warning("Hosted environment lookup failed", exc_info=True)
        return HostedEnvironment(uid=str(uid), status="not_found" if exc.status_code == 404 else "unavailable")
    except DoesNotExist:
        return HostedEnvironment(uid=str(uid), status="not_found")
    except Exception:
        logger.exception("Hosted environment lookup failed")
        return HostedEnvironment(uid=str(uid), status="unavailable")


def branch_agent() -> HostedAgent:
    """The Harness Agent this API's branch deploys (ADR 0019); a branch deploys at most one.

    A failed lookup raises, so the cache keeps no failure.
    """
    from mainsequence.client.agent_runtime_models import Agent
    from mainsequence.code_repository_context import get_code_repository_context

    branch_uid = get_code_repository_context().code_repository_branch_uid
    agents = [agent for agent in Agent.filter(timeout=30)
              if branch_uid and agent.code_repository_branch_uid == branch_uid]
    if len(agents) != 1:
        return HostedAgent(uid=None, status="not_found")
    return HostedAgent(uid=agents[0].uid, status="verified", name=agents[0].name)


def cached_agent(cache: PlatformCache[UUID, HostedAgent], environment_uid: UUID | None) -> HostedAgent:
    if environment_uid is None:
        return HostedAgent(uid=None, status="not_configured")
    try:
        return cache.get(environment_uid, branch_agent)
    except Exception:
        logger.exception("Hosted agent lookup failed")
        return HostedAgent(uid=None, status="unavailable")


@router.get("/runtime-context/", response_model=RuntimeContext, response_model_exclude_unset=True)
def runtime_context(
    request: Request, response: Response,
    caller: AdmittedCaller = Depends(admit_request),
    transfer_contract: int | None = None,
):
    state = request.app.state.runtime
    from metatables.api.app.configuration import DeploymentConfiguration
    control = getattr(request.app.state, "runtime_control", None)
    deployment = DeploymentConfiguration.load(state.config.configuration_path)
    workspace = state.workspace
    selection = "runtime_binding"
    environment = None if state.config.local_mode else cached_environment(state.environment_cache, caller.environment_uid)
    from metatables.transfer_contract import DEFAULT_LIMITS

    result = {
        "credential_store": state.credential_store.descriptor(),
        "is_admin": caller.is_admin,
        "user_uid": str(caller.user_uid),
        "local_mode": state.config.local_mode,
        "local_mode_available": deployment.local_mode_available,
        "runtime_instance_id": runtime_instance_id(state) if control else None,
        "api_endpoint": f"http://{state.config.expected_host}" if state.config.local_mode else str(request.base_url).rstrip("/"),
        "hosted_environment": environment,
        # The Analyst an application's assistant talks to, in the same Environment (ADR 0019).
        "hosted_agent": None if state.config.local_mode else cached_agent(state.agent_cache, caller.environment_uid),
        "git_source": source_descriptor(workspace.source) if workspace else None,
        "data_source_selection": selection,
        "bootstrap": state.bootstrap.descriptor(caller.user_uid, is_admin=caller.is_admin) if state.bootstrap else None,
        "data_source_error": None,
        "data_source": None, "dialect": None, "paramstyle": None,
        "default_schema": None,
    }
    if transfer_contract == 1:
        from metatables.api.backend.backends.connection_pool import concurrency
        result["transfer_limits"] = DEFAULT_LIMITS.model_copy(
            update={"concurrent_requests": concurrency()}).model_dump()
    response.headers["Cache-Control"] = "no-store"
    if state.bootstrap is not None and not state.bootstrap.active:
        result["data_source_error"] = "runtime_not_initialized"
        return result
    try:
        provider = data_source_provider(state)
        uid = state.binding.source_uid or provider.default_uid()
        metadata = provider.metadata(uid)
    except DataSourceIntegrationError as exc:
        if exc.code != "default_data_source_not_configured":
            logger.warning("Runtime DataSource metadata is unavailable", exc_info=True)
        result["data_source_error"] = "data_source_not_configured" if exc.code == "default_data_source_not_configured" else "data_source_unavailable"
        return result
    except (KeyError, ValueError, RuntimeError, SQLAlchemyError):
        logger.warning("Runtime DataSource metadata is unavailable", exc_info=True)
        result["data_source_error"] = "data_source_unavailable"
        return result
    if metadata is None:
        result["data_source_error"] = "data_source_unavailable"
        return result
    result["data_source"] = {
        "uid": str(metadata.uid), "class_type": metadata.class_type,
        "status": metadata.status, "display_name": metadata.display_name,
        "storage_access_mode": metadata.storage_access_mode,
    }
    from metatables.api.backend.backends.registry import engine_descriptor
    descriptor = engine_descriptor(metadata.class_type)
    if metadata.status != 'AVAILABLE' or metadata.storage_access_mode == 'disabled':
        result['data_source_error'] = 'data_source_unavailable'
    else:
        result.update(dialect=descriptor.dialect, paramstyle=descriptor.paramstyle,
                      default_schema=metadata.default_schema)
    return result
