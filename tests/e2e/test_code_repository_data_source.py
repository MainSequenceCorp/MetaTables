"""MetaTables resolves branch DataSources through SDK capabilities."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from mainsequence.client import base as sdk_base

from metatables import code_repository_data_source as context_module
from metatables.models import DataSource


def _context(source_uid):
    return SimpleNamespace(
        code_repository_branch_uid=str(uuid4()),
        code_repository_branch=SimpleNamespace(metatables_data_source_uid=source_uid),
    )


def test_resolves_current_available_data_source_by_uid(monkeypatch):
    uid = str(uuid4())
    source = SimpleNamespace(uid=uid, status="AVAILABLE")
    monkeypatch.setattr(
        context_module,
        "require_code_repository_branch_context",
        lambda operation, *, context: context,
    )
    monkeypatch.setattr(DataSource, "get_by_uid", classmethod(lambda cls, value: source))
    assert context_module.require_code_repository_metatables_data_source(
        "test", context=_context(uid)
    ) is source


def test_resolver_uses_sdk_data_source_lookup(monkeypatch):
    uid = str(uuid4())
    calls = []
    monkeypatch.setattr(
        context_module,
        "require_code_repository_branch_context",
        lambda operation, *, context: context,
    )

    def fake_platform_request(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"uid": uid, "status": "AVAILABLE", "class_type": "postgresql"},
        )

    monkeypatch.setattr(sdk_base, "make_request", fake_platform_request)
    source = context_module.require_code_repository_metatables_data_source(
        "test", context=_context(uid)
    )
    assert isinstance(source, DataSource)
    assert source.uid == uid
    assert len(calls) == 1
    assert calls[0]["r_type"] == "GET"
    from mainsequence.client import DataSource as SDKDataSource
    assert calls[0]["url"] == f"{SDKDataSource.get_object_url()}/{uid}/"


def test_missing_branch_data_source_fails_before_http(monkeypatch):
    monkeypatch.setattr(
        context_module,
        "require_code_repository_branch_context",
        lambda operation, *, context: context,
    )
    monkeypatch.setattr(
        DataSource,
        "get_by_uid",
        classmethod(lambda cls, uid: pytest.fail("HTTP lookup should not run")),
    )
    with pytest.raises(context_module.CodeRepositoryDataSourceContextRequiredError):
        context_module.require_code_repository_metatables_data_source(
            "test", context=_context(None)
        )


@pytest.mark.parametrize("status", ["DISABLED", "", None])
def test_inactive_data_source_fails_closed(monkeypatch, status):
    uid = str(uuid4())
    monkeypatch.setattr(
        context_module,
        "require_code_repository_branch_context",
        lambda operation, *, context: context,
    )
    monkeypatch.setattr(
        DataSource,
        "get_by_uid",
        classmethod(lambda cls, value: SimpleNamespace(uid=value, status=status)),
    )
    with pytest.raises(context_module.CodeRepositoryDataSourceContextRequiredError):
        context_module.require_code_repository_metatables_data_source(
            "test", context=_context(uid)
        )


def test_mismatched_data_source_fails_closed(monkeypatch):
    uid = str(uuid4())
    monkeypatch.setattr(
        context_module,
        "require_code_repository_branch_context",
        lambda operation, *, context: context,
    )
    monkeypatch.setattr(
        DataSource,
        "get_by_uid",
        classmethod(lambda cls, value: SimpleNamespace(uid=str(uuid4()), status="AVAILABLE")),
    )
    with pytest.raises(context_module.CodeRepositoryDataSourceContextRequiredError):
        context_module.require_code_repository_metatables_data_source(
            "test", context=_context(uid)
        )
