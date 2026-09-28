"""Explicit fixtures for isolated catalog/client tests."""
from types import SimpleNamespace

import pytest


@pytest.fixture
def stub_source_metadata(monkeypatch):
    from api.app.routes import table_response
    class Provider:
        def metadata(self, uid, **scope):
            return SimpleNamespace(uid=uid, class_type='postgresql', status='AVAILABLE',
                storage_access_mode='read_write',
                display_name='Fixture DataSource', environment_name='Fixture Environment', extra_arguments={})
    monkeypatch.setattr(table_response, 'response_data_source_provider', lambda request: Provider())
