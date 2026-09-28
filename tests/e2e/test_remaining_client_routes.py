"""Closed client/backend tests for registration, SQL, migration and inherited CRUD."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest

pytestmark = pytest.mark.usefixtures("stub_source_metadata")
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from api.app.auth.boundary import AdmittedCaller, admit_request
from api.app.auth.local_actor import catalog_session
from api.app.main import app
from api.app.routes.migration_connection import migration_issuer
from api.app.routes.table_cascade import cascade_deleter
from api.app.routes.table_introspection import data_source_provider, physical_introspector
from api.app.routes.table_registration import physical_creator
from api.app.routes.table_sql import sql_executor
from api.backend.domain.data_source_rules import CAPABILITIES, DataSourceCapabilities
from api.backend.integrations.postgresql_migrations import MigrationCredential
from api.backend.integrations.postgresql_sql import SQLExecutionError
from api.backend.integrations.runtime_data_sources import ConnectionSettings, RuntimeDataSource
from api.backend.persistence.actor_membership import ActorMembershipRepository
from api.backend.persistence.catalog import CatalogRepository
from api.backend.persistence.grants import GrantRepository
from api.backend.persistence.models import Base, PhysicalOperation, TimeIndexTable
from api.backend.persistence.models import MetaTable as StoredTable
from metatables import MetaTable, TimeIndexMetaTable

CONTRACT = {'physical': {}, 'columns': [{'name': 'observed_at', 'data_type': 'datetime'},
    {'name': 'value', 'data_type': 'int64'}], 'indexes': [], 'foreign_keys': []}

@pytest.fixture
def closed_app(tmp_path, monkeypatch):
    from mainsequence.client import base

    from metatables import models
    engine = create_engine(f'sqlite+pysqlite:///{tmp_path / "catalog.sqlite"}')
    @event.listens_for(engine, 'connect')
    def foreign_keys(connection, _record):
        connection.execute('PRAGMA foreign_keys=ON')
    Base.metadata.create_all(engine)
    org, env, user, source_uid = (uuid4() for _ in range(4))
    with Session(engine) as session:
        CatalogRepository(session).set_environment_protection(organization_uid=org, environment_uid=env, protected=False)
        ActorMembershipRepository(session).set_organization_member(organization_uid=org, user_uid=user, active=True)
        session.commit()
    source = RuntimeDataSource(uid=source_uid, organization_uid=org, environment_uid=env,
        class_type='postgresql', status='AVAILABLE',
        capabilities=DataSourceCapabilities(uid=source_uid, organization_uid=org,
            storage_access_mode='read_write', default_schema='public', enabled_capabilities=CAPABILITIES),
        connection=ConnectionSettings(host='localhost', port=5432, database_name='fixture', database_user='fixture',
            password=None, ssl_mode='disable', default_schema='public', default_charset=None,
            connection_timezone=None, tls_ca_certificate=None, tls_client_certificate=None, tls_client_key=None))
    calls = []
    class Sources:
        def get(self, uid, **scope):
            assert uid == source_uid and scope == {'organization_uid': org, 'environment_uid': env}
            calls.append(('source', uid))
            return source
    def session_dep():
        with Session(engine) as session:
            yield session
    def introspect(**kwargs):
        calls.append(('introspect', kwargs))
        return {'schema_name': kwargs['physical_schema'], 'table_name': kwargs['physical_table_name'],
                'columns': [{'name': 'observed_at', 'data_type': 'timestamp with time zone', 'ordinal_position': 1},
                            {'name': 'value', 'data_type': 'bigint', 'ordinal_position': 2}], 'indexes': [], 'constraints': []}
    app.dependency_overrides[catalog_session] = session_dep
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=user, environment_uid=env)
    app.dependency_overrides[data_source_provider] = lambda: Sources()
    app.dependency_overrides[physical_creator] = lambda: lambda **kw: calls.append(('create', kw))
    app.dependency_overrides[physical_introspector] = lambda: introspect
    app.dependency_overrides[cascade_deleter] = lambda: lambda **kw: calls.append(('cascade', kw))
    try:
        with TestClient(app) as http:
            def request(*, r_type, url, payload=None, **kw):
                target = urlsplit(url)
                return http.request(r_type, target.path + ('?' + target.query if target.query else ''), json=(payload or {}).get('json'),
                                    params=(payload or {}).get('params'))
            for cls in (MetaTable, TimeIndexMetaTable):
                monkeypatch.setattr(cls, 'ROOT_URL', 'https://metatables.test')
                monkeypatch.setattr(cls, 'build_session', classmethod(lambda cls: object()))
                monkeypatch.setattr(cls, '_sdk_owned_query_context', classmethod(lambda cls, *args: {'code_repository_branch_uid': str(uuid4())}))
                monkeypatch.setattr(cls, '_with_sdk_owned_create_context', classmethod(lambda cls, operation, values: values))
            monkeypatch.setattr(models, 'make_request', request)
            monkeypatch.setattr(base, 'make_request', request)
            monkeypatch.setattr(models, '_with_current_metatable_code_repository_context', lambda payload: models._payload_json(payload))
            monkeypatch.setattr(models, '_with_current_metatable_code_repository_context_collection', lambda payload: payload)
            yield SimpleNamespace(http=http, engine=engine, org=org, env=env, user=user, source=source, calls=calls)
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def reservation(source_uid, name='reserved'):
    return {'data_source_uid': str(source_uid), 'physical_schema': 'public', 'physical_table_name': name, 'table_contract': {**CONTRACT, 'physical': {'schema': 'public', 'table_name': name}},
            'is_alembic_managed': True, 'migration_package': 'example', 'migration_namespace': 'data',
            'migration_provider_key': 'example:data'}


def test_public_registration_bulk_and_time_index_get_or_create(closed_app):
    f = closed_app
    table = MetaTable.register(data_source_uid=str(f.source.uid), management_mode='platform_managed',
                               identifier='registered', table_contract=CONTRACT)
    again = MetaTable.register(data_source_uid=str(f.source.uid), management_mode='platform_managed',
                               identifier='registered', table_contract=CONTRACT)
    assert table.uid == again.uid and table.provisioning_status == 'active'
    assert len([call for call in f.calls if call[0] == 'create']) == 1
    rows = MetaTable.bulk_create([reservation(f.source.uid, 'r1'), reservation(f.source.uid, 'r2')])
    assert len(rows) == 2 and all(row.provisioning_status == 'reserved' for row in rows)
    assert len([call for call in f.calls if call[0] == 'create']) == 1
    indexed = TimeIndexMetaTable.register(data_source_uid=str(f.source.uid), time_index_name='observed_at',
                                         identifier='time', table_contract=CONTRACT)
    same = TimeIndexMetaTable.get_or_create(data_source_uid=str(f.source.uid), time_index_name='observed_at',
                                           identifier='time', table_contract=CONTRACT)
    assert indexed.uid == same.uid
    assert indexed.time_index_name == 'observed_at'
    with Session(f.engine) as session:
        assert session.get(TimeIndexTable, UUID(indexed.uid)) is not None
        GrantRepository(session).revoke_table_grant(table_uid=UUID(table.uid), organization_uid=f.org,
            environment_uid=f.env, principal_kind='user', principal_uid=f.user)
        session.commit()
    before = len(f.calls)
    denied = f.http.post('/meta-tables/register/', json={'data_source_uid': str(f.source.uid),
        'management_mode': 'platform_managed', 'identifier': 'registered', 'table_contract': CONTRACT})
    assert denied.status_code == 422
    assert not [call for call in f.calls[before:] if call[0] in {'create', 'introspect'}]


def test_public_sql_and_migration_connection_check_local_scope(closed_app):
    f = closed_app
    table = MetaTable.register(data_source_uid=str(f.source.uid), management_mode='platform_managed', table_contract=CONTRACT)
    def execute(**kwargs):
        f.calls.append(('sql', kwargs))
        if 'DELETE' in kwargs['sql_text'] and kwargs['operation'] == 'select':
            raise SQLExecutionError(code='operation_statement_mismatch')
        return {'ok': True, 'rows': [{'value': 7}], 'truncated': False, 'row_count': 1,
                'pagination': {'limit': 1, 'offset': 0, 'returned_count': 1, 'has_more': False, 'next_offset': None}}
    app.dependency_overrides[sql_executor] = lambda: execute
    assert table.run_query('SELECT value FROM example')['results'] == [{'value': 7}]
    assert table.run_query('DELETE FROM example')['ok'] is False
    compiled = {'operation': 'select', 'statement': {'sql': 'SELECT %(v)s AS value', 'parameters': {'v': 7}},
                'scope': {'tables': [{'meta_table_uid': table.uid}]}}
    assert MetaTable.execute_operation(compiled)['rows'] == [{'value': 7}]
    mixed = {**compiled, 'scope': {**compiled['scope'], 'data_source_uid': str(uuid4())}}
    assert f.http.post('/meta-tables/execute-operation/', json=mixed).status_code == 409
    reserved = MetaTable.bulk_create([reservation(f.source.uid)])[0]
    def issue(**kwargs):
        assert kwargs['schema_names'] == frozenset({'public'})
        assert kwargs['actor_user_uid'] == f.user
        f.calls.append(('issue', kwargs))
        return MigrationCredential(data_source_uid=f.source.uid, role_name='migration', owner_role_name='owner',
            password='fixture:/ secret', expires_at=datetime.now(timezone.utc) + timedelta(minutes=15),
            database_name='fixture', application_name='fixture')
    app.dependency_overrides[migration_issuer] = lambda: issue
    credential = reserved.issue_migration_connection(package='example', migration_namespace='data')
    assert credential.ok and credential.role_name == 'migration'
    from sqlalchemy.engine import make_url
    assert make_url(credential.uri).password == 'fixture:/ secret'
    response = f.http.post(f'/meta-tables/{reserved.uid}/migration-connection/', json={})
    assert response.headers['cache-control'] == 'no-store'
    with Session(f.engine) as session:
        GrantRepository(session).revoke_table_grant(table_uid=UUID(reserved.uid), organization_uid=f.org,
            environment_uid=f.env, principal_kind='user', principal_uid=f.user)
        session.commit()
    before = len(f.calls)
    assert f.http.post(f'/meta-tables/{reserved.uid}/migration-connection/', json={}).status_code == 404
    assert len(f.calls) == before


def test_public_cascade_and_inherited_crud(closed_app):
    f = closed_app
    table = MetaTable.register(data_source_uid=str(f.source.uid), management_mode='platform_managed',
                               identifier='root', table_contract=CONTRACT)
    assert MetaTable.get(pk=table.uid).uid == table.uid
    assert MetaTable.filter(identifier='root')[0].uid == table.uid
    patched = table.patch(description='updated')
    assert patched.description == 'updated'
    assert patched.data_source.class_type == 'postgresql'
    assert patched.data_source.display_name == 'Fixture DataSource'
    cascade = table.delete_with_cascade(confirm_cascade_delete=True)
    assert cascade.deleted_meta_table_count == 1 and cascade.root_meta_table_uid == table.uid
    assert [call for call in f.calls if call[0] == 'cascade']
    assert f.http.get(f'/meta-tables/{table.uid}/').status_code == 404
    with Session(f.engine) as session:
        assert session.scalar(select(PhysicalOperation.status).where(PhysicalOperation.operation_kind == 'drop_table')) == 'applied'


def test_inherited_collection_create_and_pagination_keep_all_results(closed_app):
    f = closed_app
    one = MetaTable.create(**reservation(f.source.uid, 'created_one'))
    two = MetaTable.create(**reservation(f.source.uid, 'created_two'))
    first = f.http.get('/meta-tables/', params={'limit': 1, 'ordering': 'physical_table_name'})
    assert first.status_code == 200 and first.json()['count'] == 2
    assert first.json()['next']
    second = f.http.get(first.json()['next'])
    assert second.status_code == 200 and second.json()['next'] is None
    assert {item['uid'] for response in (first, second) for item in response.json()['results']} == {one.uid, two.uid}


def test_real_client_registration_sql_and_cascade_in_disposable_database(closed_app):
    import os
    from dataclasses import replace
    from urllib.parse import unquote, urlsplit

    import psycopg2
    from psycopg2 import sql

    from api.backend.integrations.postgresql_cascade_delete import drop_postgresql_tables
    from api.backend.integrations.postgresql_introspection import introspect_postgresql_table
    from api.backend.integrations.postgresql_sql import execute_postgresql_sql
    from api.backend.integrations.postgresql_tables import create_physical_table
    url = os.getenv('METATABLES_TEST_PHYSICAL_URL')
    if not url:
        pytest.skip('METATABLES_TEST_PHYSICAL_URL is not set')
    parsed = urlsplit(url)
    assert parsed.hostname in {'localhost', '127.0.0.1'} and parsed.path == '/metatables_test_physical'
    f = closed_app
    schema = 'mt_http_' + uuid4().hex[:12]
    source = replace(f.source, connection=replace(f.source.connection, host=parsed.hostname,
        port=parsed.port or 5432, database_name='metatables_test_physical',
        database_user=unquote(parsed.username or 'postgres'), password=unquote(parsed.password or '')))
    class Sources:
        def get(self, uid, **scope):
            assert uid == source.uid
            assert scope == {'organization_uid': f.org, 'environment_uid': f.env}
            return source
    app.dependency_overrides[data_source_provider] = lambda: Sources()
    app.dependency_overrides[physical_creator] = lambda: create_physical_table
    app.dependency_overrides[physical_introspector] = lambda: introspect_postgresql_table
    app.dependency_overrides[sql_executor] = lambda: execute_postgresql_sql
    app.dependency_overrides[cascade_deleter] = lambda: drop_postgresql_tables
    admin = psycopg2.connect(url)
    try:
        table = MetaTable.register(data_source_uid=str(source.uid), management_mode='platform_managed',
            physical_schema=schema, identifier='physical', table_contract={**CONTRACT,
                'columns': [{'name': 'uid', 'data_type': 'uuid', 'primary_key': True},
                            {'name': 'value', 'data_type': 'int64'}]})
        assert table.provisioning_status == 'active'
        relation = f'"{schema}"."{table.physical_table_name}"'
        operation = {'operation': 'insert', 'statement': {'sql': f'INSERT INTO {relation} (uid, value) VALUES (%(uid)s::UUID, %(v)s) RETURNING uid, value',
                    'parameters': {'uid': None, 'v': 7}}, 'scope': {'tables': [{'meta_table_uid': table.uid, 'access': 'write'}]}}
        inserted = MetaTable.execute_operation(operation)
        assert inserted['rows'][0]['value'] == 7 and inserted['rows'][0]['uid']
        assert table.run_query(f'SELECT value FROM {relation}')['results'] == [{'value': 7}]
        with admin, admin.cursor() as cursor:
            cursor.execute(sql.SQL('CREATE VIEW {} AS SELECT * FROM {}').format(
                sql.Identifier(schema, 'outside_catalog_view'), sql.Identifier(schema, table.physical_table_name)))
        deleted = table.delete_with_cascade(confirm_cascade_delete=True)
        assert deleted.deleted_meta_tables[0].physical_table_drop_cascade
        with admin, admin.cursor() as cursor:
            cursor.execute('SELECT to_regclass(%s)', (f'{schema}.outside_catalog_view',))
            assert cursor.fetchone()[0] is None
        assert f.http.get(f'/meta-tables/{table.uid}/').status_code == 404
    finally:
        with admin, admin.cursor() as cursor:
            cursor.execute(sql.SQL('DROP SCHEMA IF EXISTS {} CASCADE').format(sql.Identifier(schema)))
        admin.close()


def test_response_hydration_looks_up_only_visible_sources_and_preserves_orphans(closed_app, monkeypatch):
    from api.app.routes import table_response
    from api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
    f = closed_app
    table = MetaTable.register(data_source_uid=str(f.source.uid), management_mode='platform_managed', table_contract=CONTRACT)
    calls = []
    class MissingSource:
        def metadata(self, uid, **scope):
            calls.append(uid)
            raise DataSourceIntegrationError('data_source_not_available')
    monkeypatch.setattr(table_response, 'response_data_source_provider', lambda request: MissingSource())
    response = f.http.post('/meta-tables/filter/', json={'uids': [table.uid]})
    assert response.status_code == 200 and response.json()['results'][0]['data_source']['uid'] == str(f.source.uid)
    assert calls == [f.source.uid]
    with Session(f.engine) as session:
        GrantRepository(session).revoke_table_grant(table_uid=UUID(table.uid), organization_uid=f.org,
            environment_uid=f.env, principal_kind='user', principal_uid=f.user)
        session.commit()
    calls.clear()
    assert f.http.post('/meta-tables/filter/', json={'uids': [table.uid]}).json()['count'] == 0
    assert not calls


def test_inherited_update_and_run_reads_use_output_grants(closed_app, monkeypatch):
    from api.backend.persistence.updates import UpdateRepository
    from metatables import TableUpdateRun, TimeIndexTableUpdate, TimeIndexTableUpdateDetails
    f = closed_app
    table = TimeIndexMetaTable.register(data_source_uid=str(f.source.uid), time_index_name='observed_at',
        identifier='read_updates', table_contract=CONTRACT)
    with Session(f.engine) as session:
        node, _ = UpdateRepository(session).get_or_create_update(output_table_uid=UUID(table.uid), update_hash='reader',
            build_configuration={'configuration_schema_version': 2,
                'table_updater_class_import_path': {'module': 'examples','qualname': 'Reader'}},
            code_repository_branch_uid=uuid4())
        run = UpdateRepository(session).create_run_record(update_uid=node.uid, started_at=datetime.now(timezone.utc))
        node_uid, run_uid = str(node.uid), str(run.uid)
        session.commit()
    for cls in (TimeIndexTableUpdate, TableUpdateRun, TimeIndexTableUpdateDetails):
        monkeypatch.setattr(cls, 'ROOT_URL', 'https://metatables.test')
    node = TimeIndexTableUpdate.get(pk=node_uid)
    assert node.output_table.uid == table.uid
    patched = node.patch(ogm_dependencies_linked=True)
    assert patched.ogm_dependencies_linked is True
    monkeypatch.setenv('METATABLES_SOURCE_CODE_BASE_URL', 'https://code.test/')
    patched = node.patch(table_updater_source_code='updaters/source.py')
    assert patched.table_updater_source_code == 'https://code.test/updaters/source.py'
    assert TimeIndexTableUpdate.filter(update_hash='reader')[0].uid == node_uid
    assert TableUpdateRun.get(pk=run_uid).table_update_uid == node_uid
    assert TableUpdateRun.filter(table_update_uid=node_uid)[0].uid == run_uid
    assert TimeIndexTableUpdateDetails.get(pk=node_uid).table_update_uid == node_uid
    with Session(f.engine) as session:
        GrantRepository(session).revoke_table_grant(table_uid=UUID(table.uid), organization_uid=f.org,
            environment_uid=f.env, principal_kind='user', principal_uid=f.user)
        session.commit()
    assert f.http.get(f'/table-update-runs/{run_uid}/').status_code == 404
    assert f.http.get('/time-index-table-updates/').json()['count'] == 0
    assert f.http.patch(f'/time-index-table-updates/{node_uid}/', json={'ogm_dependencies_linked': False}).status_code == 404
    assert f.http.delete(f'/time-index-table-updates/{node_uid}/').status_code == 404


def test_update_delete_removes_only_update_history_and_links(closed_app, monkeypatch):
    from api.backend.persistence.models import (
        UpdateDependency,
        UpdateDetails,
        UpdateNode,
        UpdateRun,
        UpdateTableDependency,
    )
    from api.backend.persistence.updates import UpdateRepository
    from metatables import TimeIndexTableUpdate
    f = closed_app
    table = TimeIndexMetaTable.register(data_source_uid=str(f.source.uid), time_index_name='observed_at',
        identifier='delete_updates', table_contract=CONTRACT)
    with Session(f.engine) as session:
        repository = UpdateRepository(session)
        config = {'configuration_schema_version': 2, 'table_updater_class_import_path': {'module': 'example', 'qualname': 'Updater'}}
        parent, _ = repository.get_or_create_update(output_table_uid=UUID(table.uid), update_hash='parent', build_configuration=config, code_repository_branch_uid=uuid4())
        node, _ = repository.get_or_create_update(output_table_uid=UUID(table.uid), update_hash='deleted', build_configuration=config, code_repository_branch_uid=parent.code_repository_branch_uid)
        child, _ = repository.get_or_create_update(output_table_uid=UUID(table.uid), update_hash='child', build_configuration=config, code_repository_branch_uid=parent.code_repository_branch_uid)
        repository.add_upstream_update(update_uid=child.uid, upstream_uid=node.uid)
        repository.add_upstream_update(update_uid=node.uid, upstream_uid=parent.uid)
        repository.add_upstream_table(update_uid=node.uid, table_uid=UUID(table.uid))
        run = repository.create_run_record(update_uid=node.uid, started_at=datetime.now(timezone.utc))
        node_uid, parent_uid, run_uid, child_uid = node.uid, parent.uid, run.uid, child.uid
        session.get(UpdateDetails, node.uid).active_update = True
        session.commit()
    monkeypatch.setattr(TimeIndexTableUpdate, 'ROOT_URL', 'https://metatables.test')
    node = TimeIndexTableUpdate.get(pk=str(node_uid))
    before = len(f.calls)
    assert f.http.delete(f'/time-index-table-updates/{node_uid}/').status_code == 409
    with Session(f.engine) as session:
        session.get(UpdateDetails, node_uid).active_update = False
        session.commit()
    node.delete()
    assert len(f.calls) == before
    with Session(f.engine) as session:
        assert session.get(UpdateNode, node_uid) is None
        assert session.get(UpdateRun, run_uid) is None
        assert session.get(UpdateNode, parent_uid) is not None
        assert session.get(UpdateNode, child_uid) is not None
        assert session.get(StoredTable, UUID(table.uid)) is not None
        assert session.scalar(select(UpdateDependency.update_uid).where((UpdateDependency.update_uid == node_uid) | (UpdateDependency.upstream_update_uid == node_uid))) is None
        assert session.scalar(select(UpdateTableDependency.update_uid).where(UpdateTableDependency.update_uid == node_uid)) is None


def test_time_index_inherited_routes_exclude_relational_rows(closed_app):
    f = closed_app
    ordinary = MetaTable.register(data_source_uid=str(f.source.uid), management_mode='platform_managed',
        identifier='ordinary', table_contract=CONTRACT)
    indexed = TimeIndexMetaTable.register(data_source_uid=str(f.source.uid), time_index_name='observed_at',
        identifier='indexed', table_contract=CONTRACT)
    response = f.http.post('/time-index-meta-tables/filter/', json={'uids': [ordinary.uid, indexed.uid], 'time_indexed': False})
    assert response.status_code == 200
    assert [row['uid'] for row in response.json()['results']] == [indexed.uid]
    assert f.http.post(f'/time-index-meta-tables/{ordinary.uid}/validate-contract', json={}).status_code == 404
    assert f.http.patch(f'/time-index-meta-tables/{ordinary.uid}/', json={'description': 'incorrect kind'}).status_code == 404
    assert f.http.delete(f'/time-index-meta-tables/{ordinary.uid}/').status_code == 404
    assert f.http.get(f'/meta-tables/{ordinary.uid}/').status_code == 200
