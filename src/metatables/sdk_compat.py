"""Validate the SDK interfaces required by this MetaTables development version."""

from importlib.metadata import version
from inspect import signature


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
        try:
            signature(DataSource.get_runtime_connection).bind("00000000-0000-0000-0000-000000000001")
        except TypeError as exc:
            raise ImportError("DataSource runtime access still requires client ownership arguments") from exc
        if not all(hasattr(DataSource, name) or name in DataSource.model_fields
                   for name in ("environment_uid", "environment_name")):
            raise ImportError("Neutral DataSource Environment metadata is unavailable")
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
