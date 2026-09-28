"""Validate the SDK interfaces required by this MetaTables development version."""

from importlib.metadata import version


def require_sdk_capabilities(*, server: bool = False) -> None:
    try:
        from mainsequence.client import DataSource
        from mainsequence.client.models_data_sources import DataSourceRuntimeError
        from mainsequence.code_repository_context import (
            get_git_source_context,
            validate_git_source_context,
        )
        if not callable(get_git_source_context) or not callable(validate_git_source_context):
            raise ImportError("Independent SDK Git source context is unavailable")
        assert DataSourceRuntimeError is not None
        if not callable(getattr(DataSource, "get_runtime_connection", None)):
            raise ImportError("DataSource.get_runtime_connection is unavailable")
        if server:
            from mainsequence.server.caller_assertions import CallerAssertionVerifier
            if not callable(getattr(CallerAssertionVerifier, "from_environment", None)):
                raise ImportError("CallerAssertionVerifier.from_environment is unavailable")
    except ImportError as exc:
        raise ImportError(
            "MetaTables requires a compatible mainsequence SDK with DataSource runtime access "
            "and the server extra. Install the documented local SDK checkout before MetaTables; "
            "see docs/client/installation-and-connection.md."
        ) from exc


if __name__ == "__main__":
    require_sdk_capabilities(server=True)
    print(f"Compatible mainsequence SDK interfaces found (distribution {version('mainsequence')}).")
