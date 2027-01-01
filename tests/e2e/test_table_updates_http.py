"""The Admin Updates tab uses a real table-scoped, permission-checked API page."""

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.main import create_app
from metatables.api.app.runtime import RuntimeConfig
from metatables.api.backend.domain.catalog_rules import TableRegistration, TimeIndexSpec
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import Base, UpdateDetails
from metatables.api.backend.persistence.updates import UpdateRepository


@pytest.fixture
def table_updates_app(tmp_path, stub_source_metadata):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    user, team, source, branch = uuid4(), uuid4(), uuid4(), uuid4()
    tables, updates = {}, {}
    with Session(engine) as session:
        for name in ('selected', 'other', 'empty', 'hidden', 'hidden_empty', 'relational'):
            table = CatalogRepository(session).register_table(TableRegistration(
                data_source_uid=source, physical_table_name=name, identifier=f'test.{name}',
                management_mode='external_registered', schema_management_mode='external_registered',
                provisioning_status='active',
                time_index=None if name == 'relational' else TimeIndexSpec(
                    time_index_name='time_index', index_names=('time_index',),
                    columns_by_name={'time_index': 'datetime'},
                ),
            ))
            tables[name] = table.uid
            if not name.startswith('hidden'):
                GrantRepository(session).set_table_grant(
                    table_uid=table.uid, principal_kind='user', principal_uid=user, role="data_viewer",
                )
            for index in range(2 if name == 'selected' else 1 if name in {'other', 'hidden'} else 0):
                update = UpdateRepository(session).register_update(
                    output_table_uid=table.uid, update_hash=f'{name}_{index}',
                    build_configuration={'configuration_schema_version': 2,
                        'table_updater_class_import_path': {'module': 'example', 'qualname': 'Producer'}},
                    source_code_git_hash='a' * 40,
                    code_repository_branch_uid=branch if (name, index) == ('selected', 0) else None,
                )
                details = session.get(UpdateDetails, update.uid)
                details.active_update_status = 'E'
                details.error_on_last_update = True
                details.last_update = datetime(2026, 9, 29, 12, 0, tzinfo=timezone.utc)
                details.update_priority = 4
                updates.setdefault(name, set()).add(str(update.uid))
        session.commit()

    def sessions():
        with Session(engine) as session:
            yield session

    app = create_app(RuntimeConfig.from_environment({}))
    app.dependency_overrides[catalog_session] = sessions
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(
        user_uid=user, active_team_uids=frozenset({team}))
    try:
        with TestClient(app) as http:
            yield SimpleNamespace(http=http, app=app, engine=engine, tables=tables,
                                  updates=updates, user=user, team=team, branch=branch)
    finally:
        engine.dispose()


@pytest.mark.parametrize('resource', ['meta-tables', 'time-index-meta-tables'])
@pytest.mark.parametrize('slash', ['', '/'])
def test_table_updates_returns_only_its_producers_and_native_view_fields(table_updates_app, resource, slash):
    f = table_updates_app
    uid = f.tables['selected']
    response = f.http.get(f'/{resource}/{uid}/updates{slash}?limit=25&offset=0', follow_redirects=False)
    assert response.status_code == 200, response.text
    page = response.json()
    assert page['count'] == 2 and page['next'] is None and page['previous'] is None
    assert {row['uid'] for row in page['results']} == f.updates['selected']
    for row in page['results']:
        assert row['output_table']['uid'] == str(uid)
        assert row['output_table']['identifier'] == 'test.selected'
        assert row['update_details']['active_update_status'] == 'E'
        assert row['update_details']['error_on_last_update'] is True
        assert row['update_details']['last_update'].startswith('2026-09-29T12:00:00')
        assert row['update_details']['update_priority'] == 4
        assert row['build_configuration']['configuration_schema_version'] == 2
        assert row['table_updater_source_code_git_hash'] == 'a' * 40
    # The declared branch, null when none was recorded (issue #89).
    assert sorted(row['code_repository_branch_uid'] or '' for row in page['results']) == ['', str(f.branch)]


def test_table_updates_pagination_preserves_table_scope(table_updates_app):
    f = table_updates_app
    path = f"/meta-tables/{f.tables['selected']}/updates"
    first = f.http.get(path, params={'limit': 1, 'offset': 0}).json()
    assert first['count'] == 2 and len(first['results']) == 1
    assert first['next'] and first['previous'] is None
    second = f.http.get(first['next']).json()
    assert second['count'] == 2 and len(second['results']) == 1
    assert second['next'] is None and second['previous']
    assert {row['uid'] for page in (first, second) for row in page['results']} == f.updates['selected']
    assert f.http.get(second['previous']).json() == first
    assert f.http.get(path + '?offset=2').json()['results'] == []


def test_admin_collection_filter_and_table_scoped_route_project_the_same_producers(table_updates_app):
    f = table_updates_app
    uid = f.tables['selected']
    scoped = f.http.get(f'/meta-tables/{uid}/updates?limit=25&offset=0')
    collection = f.http.get('/time-index-table-updates/', params={
        'output_table__uid': str(uid), 'limit': 25, 'offset': 0,
    })
    assert scoped.status_code == collection.status_code == 200
    # Only the scoped route adds the declared branch; released clients parse the
    # collection with extra="forbid" (issue #89).
    assert all('code_repository_branch_uid' not in row for row in collection.json()['results'])
    branchless = [{k: v for k, v in row.items() if k != 'code_repository_branch_uid'}
                  for row in scoped.json()['results']]
    assert {**scoped.json(), 'results': branchless} == collection.json()
    assert {row['uid'] for row in collection.json()['results']} == f.updates['selected']
    hidden = f.http.get('/time-index-table-updates/', params={'output_table__uid': str(f.tables['hidden'])})
    assert hidden.status_code == 200 and hidden.json()['count'] == 0 and hidden.json()['results'] == []


def test_namespace_filters_of_the_collection_combine(table_updates_app):
    f = table_updates_app
    for hidden, named in (('false', 'output_table__namespace__contains'), ('true', 'output_table__namespace__in')):
        page = f.http.get('/time-index-table-updates/', params={
            named: 'nothing', 'output_table__namespace__isnull': hidden})
        assert page.status_code == 200 and page.json()['results'] == []


def test_table_updates_default_page_size_matches_the_declared_api_contract(table_updates_app):
    f = table_updates_app
    with Session(f.engine) as session:
        for index in range(24):
            UpdateRepository(session).register_update(
                output_table_uid=f.tables['selected'], update_hash=f'additional_{index}',
                build_configuration={'configuration_schema_version': 2,
                    'table_updater_class_import_path': {'module': 'example', 'qualname': 'Producer'}},
            )
        session.commit()
    response = f.http.get(f"/meta-tables/{f.tables['selected']}/updates")
    assert response.status_code == 200
    page = response.json()
    assert page['count'] == 26 and len(page['results']) == 25
    assert f.http.get(page['next']).json()['count'] == 26
    assert len(f.http.get(page['next']).json()['results']) == 1


def test_visible_empty_tables_are_empty_and_hidden_or_relational_tables_are_not_disclosed(table_updates_app):
    f = table_updates_app
    response = f.http.get(f"/meta-tables/{f.tables['empty']}/updates")
    assert response.status_code == 200
    assert response.json() == {'count': 0, 'next': None, 'previous': None, 'results': []}
    for uid in (f.tables['hidden'], f.tables['hidden_empty'], f.tables['relational'], uuid4()):
        for resource in ('meta-tables', 'time-index-meta-tables'):
            response = f.http.get(f'/{resource}/{uid}/updates')
            assert response.status_code == 404


def test_table_updates_recheck_revoked_reader_and_current_team_grants(table_updates_app):
    f = table_updates_app
    uid = f.tables['selected']
    path = f'/meta-tables/{uid}/updates'
    with Session(f.engine) as session:
        GrantRepository(session).revoke_table_grant(table_uid=uid, principal_kind='user', principal_uid=f.user)
        session.commit()
    assert f.http.get(path).status_code == 404
    with Session(f.engine) as session:
        GrantRepository(session).set_table_grant(table_uid=uid, principal_kind='team', principal_uid=f.team, role="data_viewer")
        session.commit()
    assert f.http.get(path).json()['count'] == 2


@pytest.mark.parametrize('query', ['limit=0', 'limit=501', 'offset=-1', 'limit=no', 'offset=no'])
def test_table_updates_validate_page_bounds(table_updates_app, query):
    f = table_updates_app
    response = f.http.get(f"/meta-tables/{f.tables['selected']}/updates?{query}")
    assert response.status_code == 422


def test_table_updates_cannot_switch_output_scope_through_query_filters(table_updates_app):
    f = table_updates_app
    response = f.http.get(f"/meta-tables/{f.tables['selected']}/updates", params={
        'output_table__uid': str(f.tables['other']), 'output_table__uid__in': str(f.tables['hidden']),
    })
    assert response.status_code == 200
    assert {row['uid'] for row in response.json()['results']} == f.updates['selected']
