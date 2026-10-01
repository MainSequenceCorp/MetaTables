"""Private, temporary libpq TLS files for a migration connection."""

import os
import ssl
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory


@contextmanager
def migration_tls_arguments(material, *, dialect="postgresql"):
    """Keep credential files only for the lifetime of the migration engine."""
    with TemporaryDirectory(prefix="metatables-migration-tls-") as directory:
        arguments = {}
        for key, field in (
            ("sslrootcert", "ca_certificate"),
            ("sslcert", "client_certificate"),
            ("sslkey", "client_key"),
        ):
            value = (material or {}).get(field)
            if not value:
                continue
            path = Path(directory) / (field + ".pem")
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, "w") as stream:
                stream.write(value)
            arguments[key] = str(path)
        if dialect == "mysql":
            mode = (material or {}).get("ssl_mode", "verify-full")
            tls = None
            if mode != "disable":
                tls = ssl.create_default_context(cadata=(material or {}).get("ca_certificate"))
                tls.check_hostname = mode == "verify-full"
                tls.verify_mode = (
                    ssl.CERT_REQUIRED if mode in {"verify-ca", "verify-full"} else ssl.CERT_NONE
                )
                if "sslcert" in arguments:
                    tls.load_cert_chain(arguments["sslcert"], arguments.get("sslkey"))
            yield {"ssl": tls, "ssl_disabled": tls is None, "connect_timeout": 10}
        else:
            yield arguments
