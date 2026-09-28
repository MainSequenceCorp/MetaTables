"""Hydrate public DataSource fields after the local table visibility query."""
from fastapi import HTTPException

from api.app.runtime import data_source_provider as runtime_sources
from api.backend.integrations.runtime_data_sources import DataSourceIntegrationError
from api.backend.persistence.table_response import project_meta_tables


def response_data_source_provider(request):
    return runtime_sources(request.app.state.runtime)


def project_table_response(request, session, *, rows, actor):
    sources = {}
    if rows:
        try:
            provider = response_data_source_provider(request)
        except DataSourceIntegrationError as exc:
            raise HTTPException(503, 'DataSource service is unavailable.') from exc
        for source_uid in {row.data_source_uid for row in rows}:
            try:
                sources[source_uid] = provider.metadata(source_uid, organization_uid=actor.organization_uid,
                                                   environment_uid=actor.environment_uid)
            except DataSourceIntegrationError as exc:
                # Missing/revoked source grants leave catalog ownership intact.
                # Reads show the stable UID; physical operations remain blocked.
                if exc.code in {'data_source_not_available', 'data_source_runtime_access_denied', 'local_data_source_not_found'}:
                    continue
                raise HTTPException(503, 'DataSource service is unavailable.') from exc
    return project_meta_tables(session, rows=rows, actor=actor, sources=sources)
