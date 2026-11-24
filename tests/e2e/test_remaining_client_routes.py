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

from metatables import MetaTable, TimeIndexMetaTable
from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
from metatables.api.app.auth.local_actor import catalog_session
from metatables.api.app.main import app
from metatables.api.app.routes.migration_connection import provider_storage_inspector
from metatables.api.app.routes.table_cascade import cascade_deleter
from metatables.api.app.routes.table_introspection import (
    data_source_provider,
    physical_introspector,
)
from metatables.api.app.routes.table_registration import physical_creator
from metatables.api.app.routes.table_sql import sql_executor
from metatables.api.backend.backends.contracts import SQLExecutionError
from metatables.api.backend.integrations.runtime_data_sources import (
    ConnectionSettings,
    RuntimeDataSource,
)
from metatables.api.backend.persistence.catalog import CatalogRepository
from metatables.api.backend.persistence.grants import GrantRepository
from metatables.api.backend.persistence.models import Base, PhysicalOperation, TimeIndexTable
from metatables.api.backend.persistence.models import MetaTable as StoredTable

CONTRACT = {'physical': {}, 'columns': [{'name': 'observed_at', 'data_type': 'datetime'},
    {'name': 'value', 'data_type': 'int64'}], 'indexes': [], 'foreign_keys': []}

@pytest.fixture
def closed_app(tmp_path, monkeypatch):
    from mainsequence.client import base as sdk_base

    from metatables.models import base
    engine = create_engine(f'sqlite+pysqlite:///{tmp_path / "catalog.sqlite"}')
    @event.listens_for(engine, 'connect')
    def foreign_keys(connection, _record):
        connection.execute('PRAGMA foreign_keys=ON')
    Base.metadata.create_all(engine)
    env, user, source_uid = (uuid4() for _ in range(3))
    with Session(engine) as session:
        pass
        session.commit()
    source = RuntimeDataSource(uid=source_uid, class_type='postgresql', status='AVAILABLE',
        storage_access_mode='read_write',
        connection=ConnectionSettings(host='localhost', port=5432, database_name='fixture', database_user='fixture',
            password=None, ssl_mode='disable', default_schema='public', default_charset=None,
            connection_timezone=None, tls_ca_certificate=None, tls_client_certificate=None, tls_client_key=None))
    from metatables.api.backend.backends.access import ExecutionIdentity
    from metatables.api.backend.backends.postgresql_access import PostgreSQLAccess
    monkeypatch.setattr(PostgreSQLAccess, 'admit_committed', lambda self, session, actor, **kw:
        ExecutionIdentity(actor.user_uid, 'wire-test', None, frozenset(), frozenset()))
    calls = []
    class Sources:
        def get(self, uid, **scope):
            if uid != source_uid:
                from metatables.api.backend.domain.data_source_rules import DataSourceAdmissionError
                raise DataSourceAdmissionError('execution_source_mismatch', 'Wrong runtime source', status_code=409)
            assert scope == {}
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
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user_uid=user)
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
                monkeypatch.setenv("METATABLES_API_URL", 'http://127.0.0.1:18500')
                monkeypatch.setattr(cls, 'build_session', classmethod(lambda cls: object()))
                monkeypatch.setattr(cls, '_sdk_owned_query_context', classmethod(lambda cls, *args: {'code_repository_branch_uid': str(uuid4())}))
                monkeypatch.setattr(cls, '_with_sdk_owned_create_context', classmethod(lambda cls, operation, values: values))
            monkeypatch.setattr(base, 'make_request', request)
            monkeypatch.setattr(base, 'data_request', request)
            monkeypatch.setattr(sdk_base, 'make_request', request)
            monkeypatch.setattr(base, '_with_current_metatable_code_repository_context', lambda payload: base._payload_json(payload))
            monkeypatch.setattr(base, '_with_current_metatable_code_repository_context_collection', lambda payload: payload)
            yield SimpleNamespace(http=http, engine=engine, env=env, user=user, source=source, calls=calls)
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
        GrantRepository(session).revoke_table_grant(table_uid=UUID(table.uid),
            principal_kind='user', principal_uid=f.user)
        session.commit()
    before = len(f.calls)
    denied = f.http.post('/meta-tables/register/', json={'data_source_uid': str(f.source.uid),
        'management_mode': 'platform_managed', 'identifier': 'registered', 'table_contract': CONTRACT})
    assert denied.status_code == 403 and denied.json()['detail']['code'] == 'table_not_editable'
    assert not [call for call in f.calls[before:] if call[0] in {'create', 'introspect'}]



def time_index_reservation(source_uid, name, dimensions):
    columns = [{'name': 'time_index', 'data_type': 'datetime'}, *({'name': d, 'data_type': 'int64'} for d in dimensions)]
    contract = {**CONTRACT, 'columns': columns, 'physical': {'schema': 'public', 'table_name': name},
                'table_kind': 'time_indexed', 'authoring': {'time_indexed': {
                    'time_index_name': 'time_index', 'index_names': ['time_index', *dimensions]}}}
    return {**reservation(source_uid, name), 'identifier': f'example.{name}', 'time_index_name': 'time_index',
            'table_contract': contract}


def test_bulk_reservation_rejection_names_the_failing_table(closed_app):
    f = closed_app
    ledger = time_index_reservation(f.source.uid, 'ledger',
        ['portfolio_identifier', 'event_identifier', 'event_revision', 'record_identifier'])
    response = f.http.post('/time-index-meta-tables/', json=[
        time_index_reservation(f.source.uid, 'prices', ['asset_uid']), ledger])
    assert response.status_code == 422
    detail = response.json()['detail']
    assert {key: detail[key] for key in ('item', 'identifier', 'physical_table_name')} == {
        'item': 1, 'identifier': 'example.ledger', 'physical_table_name': 'ledger'}
    [message] = detail['detail']['secondary_indexes']
    assert "'portfolio_identifier_event_identifier_event_revision_record_identifier' (70 characters)" in message
    with Session(f.engine) as session:
        assert session.scalars(select(StoredTable)).all() == []
    single = f.http.post('/time-index-meta-tables/', json=ledger)
    assert single.status_code == 422 and single.json()['detail'] == detail['detail']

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
    assert table.run_query(f'SELECT value FROM {table.physical_table_name}')['results'] == [{'value': 7}]
    assert f.http.post('/meta-tables/run-query/', json={'data_source_uid': str(f.source.uid), 'sql': 'DELETE FROM example'}).status_code == 400
    compiled = {'operation': 'select', 'statement': {'sql': 'SELECT %(v)s AS value', 'parameters': {'v': 7}},
                'data_source_uid': str(f.source.uid)}
    assert MetaTable.execute_operation(compiled)['rows'] == [{'value': 7}]
    mixed = {**compiled, 'data_source_uid': str(uuid4())}
    assert f.http.post('/meta-tables/execute-operation/', json=mixed).status_code == 409
    reserved = MetaTable.bulk_create([reservation(f.source.uid)])[0]
    # The fixture's PostgreSQL source has no database; the preflight reads storage there.
    app.dependency_overrides[provider_storage_inspector] = lambda: (
        lambda **kwargs: f.calls.append(('storage', kwargs['table_names'])) or []
    )
    response = f.http.post(f'/meta-tables/{reserved.uid}/migration-connection/', json={})
    assert response.status_code == 200, response.text
    assert response.json()['credential_kind'] == 'configured_runtime_connection'
    assert ('storage', [reserved.physical_table_name]) in f.calls
    assert not any(item[0] == 'issue' for item in f.calls)
    with Session(f.engine) as session:
        GrantRepository(session).revoke_table_grant(table_uid=UUID(reserved.uid),
            principal_kind='user', principal_uid=f.user)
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


def test_public_impact_preflight_matches_cascade_rules(closed_app):
    from metatables.api.backend.persistence.models import MetaTableForeignKey, SQLTablePolicy
    f = closed_app
    parent = MetaTable.register(data_source_uid=str(f.source.uid), management_mode='platform_managed',
                                identifier='impact_parent', table_contract=CONTRACT)
    child = MetaTable.register(data_source_uid=str(f.source.uid), management_mode='platform_managed',
                               identifier='impact_child', table_contract=CONTRACT)
    cascade = {'schema': 'public', 'table': child.physical_table_name, 'on_delete': 'cascade',
               'on_update': 'no action'}
    audit = {'schema': 'public', 'table': 'audit_log', 'on_delete': 'set null', 'on_update': 'no action'}
    with Session(f.engine) as session:
        session.add(MetaTableForeignKey(source_table_uid=UUID(child.uid), target_table_uid=UUID(parent.uid),
                                        name='fk_child_parent', source_columns=['value'],
                                        target_columns=['value'], on_delete='cascade'))
        session.add(SQLTablePolicy(table_uid=UUID(parent.uid), schema_name='public',
                                   table_name=parent.physical_table_name, writable=True,
                                   cascade_targets=[cascade, audit]))
        session.add(SQLTablePolicy(table_uid=UUID(child.uid), schema_name='public',
                                   table_name=child.physical_table_name, writable=True, cascade_targets=[]))
        session.commit()

    impact = parent.get_impact(action='delete_rows')
    nodes = {node.id: node for node in impact.nodes}
    # Referencing tables never block the delete or change who may write the parent.
    assert impact.allowed and not impact.blockers
    assert nodes[parent.uid].can_write is True and nodes[child.uid].effects == ['delete']
    assert nodes['relation:public.audit_log'].effects == ['update']
    assert nodes['relation:public.audit_log'].can_write is False
    assert {(e.source, e.effect) for e in impact.edges} == {
        (child.uid, 'cascade_delete'), ('relation:public.audit_log', 'set_null')}
    assert parent.get_impact(action='update_keys').edges == []

    dropped = parent.get_impact(action='drop_table')
    assert dropped.allowed and {n.id: n.effects for n in dropped.nodes} == {
        parent.uid: ['drop'], child.uid: ['drop']}
    retained = parent.get_impact(action='drop_table', delete_referencing_meta_tables=False)
    assert [(b.code, b.node) for b in retained.blockers] == [('retained_referencing_table', child.uid)]
    # The confirmed delete runs the same planner and refuses for the same reason.
    response = f.http.post(f'/meta-tables/{parent.uid}/delete-with-cascade/', json={
        'confirm_cascade_delete': True, 'delete_referencing_meta_tables': False})
    assert response.status_code == 409
    assert response.json()['detail'] == 'Deletion is blocked by a retained referencing table.'
    alias = f.http.get(f'/time-index-meta-tables/{parent.uid}/impact/', params={'action': 'drop_table'})
    assert alias.status_code == 404  # The time-index alias serves time-index tables only.
    assert f.http.get(f'/meta-tables/{uuid4()}/impact/', params={'action': 'drop_table'}).status_code == 404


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


def test_response_hydration_looks_up_only_visible_sources_and_preserves_orphans(closed_app, monkeypatch):
    from metatables.api.app.routes import table_response
    from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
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
        GrantRepository(session).revoke_table_grant(table_uid=UUID(table.uid),
            principal_kind='user', principal_uid=f.user)
        session.commit()
    calls.clear()
    assert f.http.post('/meta-tables/filter/', json={'uids': [table.uid]}).json()['count'] == 0
    assert not calls


def test_inherited_update_and_run_reads_use_output_grants(closed_app, monkeypatch):
    from metatables import TableUpdateRun, TimeIndexTableUpdate, TimeIndexTableUpdateDetails
    from metatables.api.backend.persistence.updates import UpdateRepository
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
        monkeypatch.setenv("METATABLES_API_URL", 'http://127.0.0.1:18500')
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
        GrantRepository(session).revoke_table_grant(table_uid=UUID(table.uid),
            principal_kind='user', principal_uid=f.user)
        session.commit()
    assert f.http.get(f'/table-update-runs/{run_uid}/').status_code == 404
    assert f.http.get('/time-index-table-updates/').json()['count'] == 0
    assert f.http.patch(f'/time-index-table-updates/{node_uid}/', json={'ogm_dependencies_linked': False}).status_code == 404
    assert f.http.delete(f'/time-index-table-updates/{node_uid}/').status_code == 404


def test_update_delete_removes_only_update_history_and_links(closed_app, monkeypatch):
    from metatables import TimeIndexTableUpdate
    from metatables.api.backend.persistence.models import (
        UpdateDependency,
        UpdateDetails,
        UpdateNode,
        UpdateRun,
        UpdateTableDependency,
    )
    from metatables.api.backend.persistence.updates import UpdateRepository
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
    monkeypatch.setenv("METATABLES_API_URL", 'http://127.0.0.1:18500')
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

def test_snapshot_endpoints_are_absent_and_datasource_query_remains(closed_app):
    f = closed_app
    paths = f.http.get('/openapi.json').json()['paths']
    assert '/meta-tables/run-query/' in paths
    assert not any('/snapshot' in path for path in paths)
    for resource in ('meta-tables', 'time-index-meta-tables'):
        for suffix in ('snapshot', 'snapshot/'):
            response = f.http.get(f'/{resource}/{uuid4()}/{suffix}')
            assert response.status_code == 404
