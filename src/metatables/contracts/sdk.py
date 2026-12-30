"""Validate the SDK interfaces required by this MetaTables development version."""

from importlib.metadata import version


def require_sdk_capabilities(*, server: bool = False) -> None:
    try:
        from mainsequence.client import (
            ResourceRelease,
            Secret,
            release_runtime_cache,
            request_deadline,
        )
        from mainsequence.client.release_calls import wait_for_release
        from mainsequence.code_repository_context import (
            get_git_source_context,
            validate_git_source_context,
        )
        if not callable(get_git_source_context) or not callable(validate_git_source_context):
            raise ImportError("Independent SDK Git source context is unavailable")
        if not callable(getattr(Secret, "get_by_uid", None)):
            raise ImportError("Platform Secret retrieval is unavailable")
        if not (callable(getattr(ResourceRelease, "call", None)) and callable(request_deadline)
                and callable(wait_for_release) and callable(getattr(release_runtime_cache, "warm_access", None))):
            raise ImportError("SDK release readiness and request deadlines are unavailable")
        import inspect

        from mainsequence.client.models_helpers import Job
        if "cpu_request" not in inspect.signature(Job.run_job).parameters:
            raise ImportError("SDK Job.run_job cannot give one run its own CPU and memory")
        if server:
            from mainsequence.client.models_user import User
            if not {"is_organization_admin", "active_team_uids"} <= set(User.model_fields):
                raise ImportError("SDK User admin and Team facts are unavailable")
            if not {"identity_type", "job_uid", "resource_release_uid", "agent_uid",
                    "managed_by_caller", "workload_name"} <= set(User.model_fields):
                raise ImportError("SDK User does not read workload identities")
            from mainsequence.client.models_user import Team
            if (any("as_caller" not in inspect.signature(read).parameters
                    for read in (User.get_by_uid, User.iter_filter, Team.get_by_uid, Team.iter_filter))
                    or "search" not in (User.FILTERSET_FIELDS or {})):
                raise ImportError("SDK directory reads as the request's caller are unavailable")
            from mainsequence.client.models_user import UserSummary
            if "member_kind" not in UserSummary.model_fields or UserSummary.model_fields["username"].is_required():
                raise ImportError("SDK Team members cannot be workload Users")
            from mainsequence.server.caller_assertions import CallerAssertionVerifier
            if not callable(getattr(CallerAssertionVerifier, "from_environment", None)):
                raise ImportError("CallerAssertionVerifier.from_environment is unavailable")
            from mainsequence.client import RequestIdentityError
            from mainsequence.client.models_user import RequestUserIdentity
            from mainsequence.server.fastapi import install_request_identity
            if not (callable(install_request_identity) and issubclass(RequestIdentityError, Exception)
                    and callable(getattr(User, "get_logged_user", None))):
                raise ImportError("SDK FastAPI request identity is unavailable")
            if ("is_organization_admin" not in RequestUserIdentity.model_fields
                    or not callable(getattr(RequestUserIdentity, "in_teams", None))
                    or "team_membership_cache_seconds" not in inspect.signature(install_request_identity).parameters):
                raise ImportError("SDK request identity does not check Team membership on demand")
            if not callable(getattr(User, "get_requester", None)):
                raise ImportError("SDK request identity does not name the requester of a delegated call")
            from mainsequence.client.agent_runtime_models import Agent
            if "runtime_update" in Agent.model_fields and Agent.model_fields["runtime_update"].is_required():
                raise ImportError("SDK Agent requires runtime_update, which platform Agent reads no longer return")
    except ImportError as exc:
        raise ImportError(
            "MetaTables requires a compatible mainsequence SDK with platform Secrets "
            "and FastAPI request identity. Install a compatible SDK artifact or the documented local checkout; "
            "see docs/client/installation-and-connection.md."
        ) from exc


if __name__ == "__main__":
    require_sdk_capabilities(server=True)
    print(f"Compatible mainsequence SDK interfaces found (distribution {version('mainsequence')}).")
