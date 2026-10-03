"""One local runtime per laptop survives checkout and branch changes without platform sources."""
import json
from dataclasses import replace
from uuid import uuid4, uuid5

import pytest
from mainsequence.code_repository_context import GitCodeRepositorySourceContext

from metatables.api.backend.integrations.data_source_provider import LocalDataSourceClient
from metatables.api.backend.integrations.local_workspace import select_local_workspace
from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError


@pytest.fixture
def scope(tmp_path):
    return GitCodeRepositorySourceContext(tmp_path / 'checkout', 'https://example.test/org/repo',
        'test', 'refs/heads/test', 'a' * 40), {'METATABLES_LOCAL_STORAGE_DIR': str(tmp_path / 'stores')}


def test_workspace_survives_branch_and_commit_changes(scope):
    source, values = scope
    first = select_local_workspace(source=source, values=values)
    assert first.catalog_path == first.tables_path
    assert not first.catalog_path.exists()
    first.catalog_path.parent.mkdir(parents=True)
    first.catalog_path.write_bytes(b'persisted')
    again = select_local_workspace(source=replace(source, commit_sha='b' * 40), values=values)
    assert again.uid == first.uid and again.catalog_path.read_bytes() == b'persisted'
    for branch in ('main', 'other', 'feature/example'):
        other = select_local_workspace(source=replace(source, repository_branch=branch,
            repository_ref=f'refs/heads/{branch}', commit_sha='c' * 40), values=values)
        assert other.uid == first.uid
        assert other.data_source.uid == first.data_source.uid
        assert other.catalog_path == first.catalog_path
        assert other.catalog_path.read_bytes() == b'persisted'
        assert other.data_source.display_name == 'Local MetaTables'


def test_checkouts_share_the_laptop_runtime(scope, tmp_path):
    source, values = scope
    first = select_local_workspace(source=source, values=values)
    other = select_local_workspace(source=replace(source, repository_root=tmp_path / 'another',
        canonical_repository_identity='https://example.test/org/other'), values=values)
    assert other.uid == first.uid
    assert other.data_source.uid == first.data_source.uid
    assert other.catalog_path == first.catalog_path == tmp_path / 'stores' / 'metatables.sqlite'


def test_existing_laptop_runtime_keeps_its_marker_identity(scope, tmp_path):
    source, values = scope
    moved = uuid4()
    marker = tmp_path / 'stores' / 'metatables.sqlite.metatables-scope.json'
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({'workspace_uid': str(moved), 'purpose': 'runtime'}))
    workspace = select_local_workspace(source=replace(source, repository_root=tmp_path / 'new-project'), values=values)
    assert workspace.uid == moved
    assert workspace.data_source.uid == uuid5(moved, 'tables')


@pytest.mark.parametrize('setting,value', [
    ('METATABLES_CATALOG_DATABASE_URL','postgresql://remote/production'),
    ('METATABLES_CATALOG_DATABASE_URL','sqlite:///:memory:'),
    ('METATABLES_CATALOG_DATABASE_URL','sqlite:///relative.sqlite'),
    ('METATABLES_LOCAL_TABLES_FILE',':memory:'),
    ('LOCAL_DATA_SOURCES_FILE','old-sources.json'),
    ('METATABLES_DATA_SOURCE_UID','hosted-source'),
])
def test_inherited_or_incompatible_storage_is_rejected(scope, setting, value):
    source, values = scope
    with pytest.raises((RuntimeError, ValueError)):
        select_local_workspace(source=source, values={**values,setting:value})


def test_source_provider_resolves_configured_uid_without_sdk_lookup(scope):
    source, values = scope
    workspace = select_local_workspace(source=source, values=values)
    physical = workspace.data_source
    provider = LocalDataSourceClient(sources={physical.uid: physical})
    assert provider.get(physical.uid) is physical
    assert physical.class_type == 'sqlite'
    assert physical.storage_access_mode == 'read_write'
    with pytest.raises(DataSourceIntegrationError, match='not_available'):
        provider.get(uuid4())


def test_concurrent_workspace_selection_reads_only_complete_scope_markers(scope):
    from concurrent.futures import ThreadPoolExecutor
    source, values = scope
    def select(_):
        return select_local_workspace(source=source, values=values)
    with ThreadPoolExecutor(max_workers=8) as pool:
        workspaces = list(pool.map(select, range(20)))
    assert len({workspace.uid for workspace in workspaces}) == 1


def test_selection_never_creates_files_or_runs_migrations(scope):
    source, values = scope
    workspace = select_local_workspace(source=source, values=values)
    assert workspace.catalog_path == workspace.tables_path
    assert not workspace.tables_path.exists()
    assert not workspace.tables_path.parent.exists()


def test_explicit_file_binding_rejects_another_workspace(scope):
    from metatables.api.backend.integrations.local_workspace import bind_workspace_files
    source, values = scope
    workspace = select_local_workspace(source=source, values=values)
    bind_workspace_files(workspace)
    with pytest.raises(RuntimeError, match="different workspace"):
        bind_workspace_files(replace(workspace, uid=uuid4()))


def test_workspace_has_one_database_path(scope):
    from dataclasses import fields
    source, values = scope
    workspace = select_local_workspace(source=source, values=values)
    assert {field.name for field in fields(workspace)} == {"uid", "source", "database_path"}
    assert workspace.catalog_path == workspace.tables_path == workspace.database_path
