import stat
from pathlib import Path

import pytest

from metatables.migrations.tls import migration_tls_arguments


@pytest.mark.parametrize('fail', [False, True])
def test_client_tls_files_are_private_and_removed_after_execution(fail):
    paths = []
    try:
        with migration_tls_arguments({'ca_certificate': 'private-ca',
                'client_certificate': 'private-cert', 'client_key': 'private-key'}) as arguments:
            assert set(arguments) == {'sslrootcert', 'sslcert', 'sslkey'}
            for path in arguments.values():
                item = Path(path)
                paths.append(item)
                assert stat.S_IMODE(item.stat().st_mode) == 0o600
                assert item.read_text().startswith('private-')
            if fail:
                raise RuntimeError('migration failed')
    except RuntimeError:
        assert fail
    assert all(not path.exists() for path in paths)


def test_client_without_configured_pem_uses_uri_tls_mode():
    with migration_tls_arguments(None) as arguments:
        assert arguments == {}
