"""Explicit fixtures for isolated catalog/client tests."""

from types import SimpleNamespace

import pytest


@pytest.fixture
def stub_git_source(monkeypatch, tmp_path):
    """SDK Git facts for tests that must also run from an unpacked distribution."""
    from mainsequence import code_repository_context

    source = code_repository_context.GitCodeRepositorySourceContext(
        tmp_path / "checkout",
        "https://example.test/team/repository",
        "test",
        "refs/heads/test",
        "a" * 40,
    )
    monkeypatch.setattr(code_repository_context, "get_git_source_context", lambda **kw: source)
    monkeypatch.setattr(code_repository_context, "validate_git_source_context", lambda: source)
    return source


@pytest.fixture
def stub_source_metadata(monkeypatch):
    from api.app.routes import table_response

    class Provider:
        def metadata(self, uid, **scope):
            return SimpleNamespace(
                uid=uid,
                class_type="postgresql",
                status="AVAILABLE",
                storage_access_mode="read_write",
                display_name="Fixture DataSource",
                environment_name="Fixture Environment",
                extra_arguments={},
            )

    monkeypatch.setattr(table_response, "response_data_source_provider", lambda request: Provider())
