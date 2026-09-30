"""Private, temporary libpq TLS files for a migration connection."""
import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory


@contextmanager
def migration_tls_arguments(material):
    """Keep credential files only for the lifetime of the migration engine."""
    with TemporaryDirectory(prefix='metatables-migration-tls-') as directory:
        arguments = {}
        for key, field in (('sslrootcert', 'ca_certificate'),
                           ('sslcert', 'client_certificate'), ('sslkey', 'client_key')):
            value = (material or {}).get(field)
            if not value:
                continue
            path = Path(directory) / (field + '.pem')
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, 'w') as stream:
                stream.write(value)
            arguments[key] = str(path)
        yield arguments
