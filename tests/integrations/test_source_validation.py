import ssl
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

from metatables.api.backend.backends.adapters.source_validation import validate_connection
from metatables.api.backend.integrations.catalog_data_sources import resolve_source
from metatables.api.backend.integrations.runtime_data_sources import DataSourceIntegrationError


def source(engine, **configuration):
    return resolve_source(SimpleNamespace(
        uid=uuid4(), class_type=engine, display_name='test', storage_access_mode='read_only',
        status='FAILED', configuration={
            'host': 'db.example.test', 'database_name': 'analytics', 'database_user': 'user',
            'password_secret_uid': str(uuid4()),
            **configuration,
        },
    ), credentials=SimpleNamespace(resolve=lambda uid, purpose: 'private;}PWD=injected'))


class Connection:
    def __init__(self, cipher='TLS_AES_256_GCM_SHA384'):
        self.cipher = cipher
        self.closed = False
        self.closed_cursors = 0
        self.statements = []

    def cursor(self):
        connection = self
        class Cursor:
            def execute(self, sql):
                connection.statements.append(sql)
            def fetchone(self):
                return ('Ssl_cipher', connection.cipher) if connection.statements[-1].startswith('SHOW') else (1,)
            def close(self):
                connection.closed_cursors += 1
        return Cursor()

    def close(self):
        self.closed = True


def test_mysql_validation_uses_tls_and_closes_resources(monkeypatch):
    connection = Connection()
    captured = {}
    def connect(**kwargs):
        captured.update(kwargs)
        return connection
    monkeypatch.setitem(sys.modules, 'pymysql', SimpleNamespace(connect=connect))
    validate_connection(source('mysql'))
    assert captured['port'] == 3306 and captured['charset'] == 'utf8mb4'
    assert captured['ssl'].verify_mode == ssl.CERT_REQUIRED
    assert captured['ssl'].check_hostname is True
    assert captured['connect_timeout'] == captured['read_timeout'] == 10
    assert connection.statements == ["SHOW SESSION STATUS LIKE 'Ssl_cipher'", 'SELECT 1']
    assert connection.closed and connection.closed_cursors == 2


def test_mysql_refuses_silent_tls_downgrade(monkeypatch):
    connection = Connection(cipher='')
    monkeypatch.setitem(sys.modules, 'pymysql', SimpleNamespace(connect=lambda **kwargs: connection))
    with pytest.raises(DataSourceIntegrationError, match='mysql_tls_required'):
        validate_connection(source('mysql', ssl_mode='require'))
    assert connection.closed and connection.closed_cursors == 1


def test_mssql_validation_escapes_credentials_and_closes_resources(monkeypatch):
    connection = Connection()
    captured = {}
    def connect(value, **kwargs):
        captured.update(value=value, **kwargs)
        return connection
    monkeypatch.setitem(sys.modules, 'pyodbc', SimpleNamespace(connect=connect))
    validate_connection(source('mssql'))
    assert 'DRIVER={ODBC Driver 18 for SQL Server}' in captured['value']
    assert 'SERVER={tcp:db.example.test,1433}' in captured['value']
    assert 'PWD={private;}}PWD=injected}' in captured['value']
    assert 'Encrypt={yes}' in captured['value'] and 'TrustServerCertificate={no}' in captured['value']
    assert captured['timeout'] == connection.timeout == 10
    assert connection.statements == ['SELECT 1']
    assert connection.closed and connection.closed_cursors == 1


@pytest.mark.parametrize('engine,module', [('mysql', 'pymysql'), ('mssql', 'pyodbc')])
def test_missing_optional_driver_has_actionable_safe_error(monkeypatch, engine, module):
    monkeypatch.setitem(sys.modules, module, None)
    with pytest.raises(DataSourceIntegrationError, match=f'{engine}_driver_unavailable'):
        validate_connection(source(engine))
