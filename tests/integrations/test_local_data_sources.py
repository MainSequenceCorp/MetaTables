"""Workspace storage is stable, branch-isolated and never falls back to platform sources."""
from dataclasses import replace
from uuid import uuid4

import pytest
from mainsequence.code_repository_context import GitCodeRepositorySourceContext

from api.backend.integrations.data_source_provider import LocalDataSourceClient
from api.backend.integrations.local_workspace import select_local_workspace
from api.backend.integrations.runtime_data_sources import DataSourceIntegrationError


@pytest.fixture
def scope(tmp_path):
    return uuid4(), GitCodeRepositorySourceContext(tmp_path / 'checkout', 'https://example.test/org/repo',
        'test', 'refs/heads/test', 'a' * 40), {'METATABLES_LOCAL_STORAGE_DIR': str(tmp_path / 'stores')}


def test_workspace_branch_checkout_and_organization_isolation(scope):
    org, source, values = scope
    first = select_local_workspace(organization_uid=org, source=source, values=values)
    first.catalog_path.write_bytes(b'persisted')
    again = select_local_workspace(organization_uid=org, source=replace(source, commit_sha='b' * 40), values=values)
    assert again.uid == first.uid and again.catalog_path.read_bytes() == b'persisted'
    for different_org, different_source in ((uuid4(), source), (org, replace(source, repository_branch='other')),
        (org, replace(source, repository_root=source.repository_root / 'another'))):
        other = select_local_workspace(organization_uid=different_org, source=different_source, values=values)
        assert other.uid != first.uid
        assert other.data_source.uid != first.data_source.uid
        assert other.catalog_path != first.catalog_path and other.tables_path != first.tables_path


def test_explicit_file_override_is_exclusive_and_keeps_catalog_separate(scope, tmp_path):
    org, source, values = scope
    target = tmp_path / 'custom.sqlite'
    values = {**values, 'METATABLES_LOCAL_TABLES_FILE': str(target)}
    workspace = select_local_workspace(organization_uid=org, source=source, values=values)
    assert workspace.tables_path == target
    assert workspace.catalog_path != target
    with pytest.raises(RuntimeError, match='different workspace'):
        select_local_workspace(organization_uid=org, source=replace(source, repository_branch='other'), values=values)
    with pytest.raises(RuntimeError, match='separate'):
        select_local_workspace(organization_uid=org, source=source,
            values={**values, 'METATABLES_CATALOG_DATABASE_URL': f'sqlite:///{target}'})


@pytest.mark.parametrize('setting,value', [
    ('METATABLES_CATALOG_DATABASE_URL','postgresql://remote/production'),
    ('METATABLES_CATALOG_DATABASE_URL','sqlite:///:memory:'),
    ('METATABLES_CATALOG_DATABASE_URL','sqlite:///relative.sqlite'),
    ('METATABLES_LOCAL_TABLES_FILE',':memory:'),
    ('LOCAL_DATA_SOURCES_FILE','old-sources.json'),
    ('METATABLES_DATA_SOURCE_UID','hosted-source'),
])
def test_inherited_or_incompatible_storage_is_rejected(scope, setting, value):
    org, source, values = scope
    with pytest.raises((RuntimeError, ValueError)):
        select_local_workspace(organization_uid=org, source=source, values={**values,setting:value})


def test_source_provider_validates_scope_without_sdk_lookup(scope):
    org, source, values = scope
    workspace = select_local_workspace(organization_uid=org, source=source, values=values)
    physical = workspace.data_source
    provider = LocalDataSourceClient(sources={physical.uid: physical})
    assert provider.get(physical.uid, organization_uid=org, environment_uid=workspace.uid) is physical
    assert physical.class_type == 'sqlite'
    assert 'supports_postgresql_connection' not in physical.capabilities.enabled_capabilities
    with pytest.raises(DataSourceIntegrationError, match='scope_mismatch'):
        provider.get(physical.uid, organization_uid=uuid4(), environment_uid=workspace.uid)
    with pytest.raises(DataSourceIntegrationError, match='not_available'):
        provider.get(uuid4(), organization_uid=org, environment_uid=workspace.uid)


def test_concurrent_workspace_selection_reads_only_complete_scope_markers(scope):
    from concurrent.futures import ThreadPoolExecutor
    org, source, values = scope
    def select(_):
        return select_local_workspace(organization_uid=org, source=source, values=values)
    with ThreadPoolExecutor(max_workers=8) as pool:
        workspaces = list(pool.map(select, range(20)))
    assert len({workspace.uid for workspace in workspaces}) == 1
