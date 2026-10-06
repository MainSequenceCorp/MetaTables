"""Validate the SDK interfaces required by this MetaTables development version."""

from importlib.metadata import version


def require_sdk_capabilities(*, server: bool = False) -> None:
    try:
        from mainsequence.client import Secret
        from mainsequence.code_repository_context import (
            get_git_source_context,
            validate_git_source_context,
        )
        if not callable(get_git_source_context) or not callable(validate_git_source_context):
            raise ImportError("Independent SDK Git source context is unavailable")
        if not callable(getattr(Secret, "get_by_uid", None)):
            raise ImportError("Platform Secret retrieval is unavailable")
        if server:
            from mainsequence.client.models_user import User
            if not {"is_organization_admin", "active_team_uids"} <= set(User.model_fields):
                raise ImportError("SDK User admin and Team facts are unavailable")
            from mainsequence.server.caller_assertions import CallerAssertionVerifier
            if not callable(getattr(CallerAssertionVerifier, "from_environment", None)):
                raise ImportError("CallerAssertionVerifier.from_environment is unavailable")
            from mainsequence.client import RequestIdentityError
            from mainsequence.client.models_user import RequestUserIdentity
            from mainsequence.server.fastapi import install_request_identity
            if not (callable(install_request_identity) and issubclass(RequestIdentityError, Exception)
                    and callable(getattr(User, "get_logged_user", None))):
                raise ImportError("SDK FastAPI request identity is unavailable")
            if not {"team_uids", "is_organization_admin"} <= set(RequestUserIdentity.model_fields):
                raise ImportError("SDK request identity does not carry the caller's Team and admin facts")
    except ImportError as exc:
        raise ImportError(
            "MetaTables requires a compatible mainsequence SDK with platform Secrets "
            "and FastAPI request identity. Install a compatible SDK artifact or the documented local checkout; "
            "see docs/client/installation-and-connection.md."
        ) from exc


if __name__ == "__main__":
    require_sdk_capabilities(server=True)
    print(f"Compatible mainsequence SDK interfaces found (distribution {version('mainsequence')}).")
