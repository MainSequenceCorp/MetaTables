"""A migration provider declares its branch's roles after finalization (ADR 0029)."""

from dataclasses import replace

import pytest

from metatables import models
from metatables.migrations import BranchAccessRefused
from tests.database_backend.provider import migration


def test_branch_access_takes_roles_below_owner_only():
    assert replace(migration, branch_access={"orders": "editor"}).branch_access == {"orders": "editor"}
    for bad in ({"orders": "owner"}, {"orders": "writer"}, {"": "editor"}):
        with pytest.raises(ValueError):
            replace(migration, branch_access=bad)


def test_the_declaration_is_sent_and_a_refusal_fails_the_migration(monkeypatch):
    sent, answers = [], []
    monkeypatch.setattr(models.Namespace, "declare_branch_access",
                        classmethod(lambda cls, roles, timeout=None: sent.append(roles) or answers.pop(0)))
    provider = replace(migration, branch_access={"orders": "editor", "orders-reporting": "editor"})
    answers.append({"applied": True, "namespaces": [
        {"namespace": "orders", "role": "editor", "status": "declared", "error": None}], "removed": ["old"]})
    statuses = []
    provider.declare_branch_access(on_status=statuses.append)
    assert sent == [{"orders": "editor", "orders-reporting": "editor"}]
    assert statuses == ["Branch access orders=editor: declared.", "Branch access removed from namespace old."]
    answers.append({"applied": True, "namespaces": [
        {"namespace": "orders-reporting", "role": "editor", "status": "refused",
         "error": {"code": "namespace_access_required", "detail": "Ask an owner."}}], "removed": []})
    with pytest.raises(BranchAccessRefused) as refused:
        provider.declare_branch_access()
    assert [row["namespace"] for row in refused.value.refused] == ["orders-reporting"]


def test_a_local_run_without_a_branch_passes_and_no_declaration_sends_nothing(monkeypatch):
    sent = []
    monkeypatch.setattr(models.Namespace, "declare_branch_access", classmethod(
        lambda cls, roles, timeout=None: sent.append(roles) or {"applied": False, "namespaces": [], "removed": []}))
    statuses = []
    replace(migration, branch_access={"orders": "editor"}).declare_branch_access(on_status=statuses.append)
    assert statuses == ["Branch access not declared: the caller is not a workload with a branch."]
    assert migration.declare_branch_access() is None and len(sent) == 1
