"""A migration provider declares its branch's roles after finalization (ADR 0029)."""

import inspect
from dataclasses import fields, replace

import pytest

import metatables.migrations as migrations_module
from metatables.api.backend.operations.branch_access import DECLARABLE_ROLES
from metatables.migrations import (
    AlembicMetaTableMigration,
    BranchAccessConflict,
    BranchAccessRefused,
    build_metatable_migration_provider,
)
from metatables.migrations.branch_access import (
    BRANCH_DECLARABLE_ROLES,
    normalize_branch_access,
    parse_branch_access_options,
)
from metatables.models.namespace import Namespace
from tests.database_backend.provider import Base, Measurement, Version, migration

# Options the builder derives instead of taking: both come from ``version_location_prefix``.
BUILDER_DERIVED = {"version_locations", "version_path"}


@pytest.fixture(autouse=True)
def fresh_process(monkeypatch):
    """Each test is its own migration Job process."""
    monkeypatch.setattr(migrations_module, "_SENT_BRANCH_ACCESS", {})


def built(namespace="contract_provider", **options):
    return build_metatable_migration_provider(
        package="tests.database_backend.provider", migration_namespace=namespace,
        script_location="tests.database_backend.provider:",
        version_location_prefix="tests.database_backend.provider:versions",
        target_metadata=Base.metadata, alembic_registry=Version, metatable_models=[Measurement], **options)


def answering(monkeypatch, sent, answer=None):
    answer = answer or {"applied": True, "namespaces": [], "removed": []}
    monkeypatch.setattr(Namespace, "declare_branch_access", classmethod(
        lambda cls, roles, timeout=None: sent.append(dict(roles)) or answer))


def test_branch_access_takes_roles_below_owner_only():
    assert replace(migration, branch_access={"orders": "editor"}).branch_access == {"orders": "editor"}
    for bad in ({"orders": "owner"}, {"orders": "writer"}, {"": "editor"},
                {"Orders": "editor", "orders ": "data_viewer"}):
        with pytest.raises(ValueError):
            replace(migration, branch_access=bad)


def test_names_are_read_as_the_api_reads_them():
    assert normalize_branch_access({" Orders ": "editor", "orders": "editor", "b": "data_viewer"}) == {
        "b": "data_viewer", "orders": "editor"}
    assert normalize_branch_access({}) == {}
    assert normalize_branch_access(None) is None


def test_the_client_declares_exactly_the_roles_the_api_accepts():
    assert BRANCH_DECLARABLE_ROLES == DECLARABLE_ROLES


def test_the_builder_passes_branch_access_and_checks_it():
    """Issue #119: a provider made by the builder, as the scaffold makes it, declares too."""
    provider = built(branch_access={"Orders": "editor"})
    assert isinstance(provider, AlembicMetaTableMigration)
    assert provider.branch_access == {"orders": "editor"}
    assert built().branch_access is None
    with pytest.raises(ValueError, match="never owner"):
        built(branch_access={"orders": "owner"})


def test_the_builder_takes_every_option_of_the_provider():
    """A new provider option must reach the builder too, or be one it derives."""
    options = {field.name for field in fields(AlembicMetaTableMigration) if field.init}
    builder = set(inspect.signature(build_metatable_migration_provider).parameters)
    assert options - BUILDER_DERIVED <= builder, sorted(options - BUILDER_DERIVED - builder)
    assert BUILDER_DERIVED <= options


def test_the_declaration_is_sent_and_a_refusal_fails_the_migration(monkeypatch):
    sent, answers = [], []
    monkeypatch.setattr(Namespace, "declare_branch_access",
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
    answering(monkeypatch, sent, {"applied": False, "namespaces": [], "removed": []})
    statuses = []
    replace(migration, branch_access={"orders": "editor"}).declare_branch_access(on_status=statuses.append)
    assert statuses == ["Branch access not declared: the caller is not a workload with a branch."]
    assert migration.declare_branch_access() is None and len(sent) == 1


def test_providers_of_one_job_that_declare_the_same_mapping_each_send_it(monkeypatch):
    sent = []
    answering(monkeypatch, sent)
    shared = {"orders": "editor"}
    built(branch_access=shared).declare_branch_access()
    built("interpolated_prices", branch_access=dict(shared)).declare_branch_access()
    built("no_declaration").declare_branch_access()
    assert sent == [shared, shared]


def test_a_second_provider_with_another_mapping_fails_before_sending(monkeypatch):
    """Each declaration replaces the branch's whole set: the second would remove the first's."""
    sent = []
    answering(monkeypatch, sent)
    built(branch_access={"orders": "editor"}).declare_branch_access()
    second = built("interpolated_prices", branch_access={"prices": "editor"})
    with pytest.raises(BranchAccessConflict) as conflict:
        second.declare_branch_access()
    assert sent == [{"orders": "editor"}]
    assert conflict.value.other_provider_key == "tests.database_backend.provider:contract_provider"
    assert conflict.value.declared == {"prices": "editor"} and conflict.value.other == {"orders": "editor"}
    # The same provider may declare again, as a downgrade after an upgrade does.
    built(branch_access={"orders": "data_viewer"}).declare_branch_access()
    assert sent[-1] == {"orders": "data_viewer"}


def test_command_line_values_become_a_mapping():
    assert parse_branch_access_options(None) is None
    assert parse_branch_access_options(["Orders=editor", "reporting = data_viewer"]) == {
        "orders": "editor", "reporting": "data_viewer"}
    for bad in (["orders"], ["orders=owner"], ["orders=editor", "ORDERS=data_viewer"]):
        with pytest.raises(ValueError):
            parse_branch_access_options(bad)
