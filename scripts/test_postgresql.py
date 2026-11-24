"""Run tests against a new, temporary loopback PostgreSQL cluster.

Requires initdb, pg_ctl and createdb on PATH. Never reuses an existing cluster.
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

PROJECT = Path(__file__).resolve().parents[1]


def main():
    from metatables.contracts.sdk import require_sdk_capabilities

    require_sdk_capabilities(server=True)
    binaries = {name: shutil.which(name) for name in ('initdb', 'pg_ctl', 'createdb')}
    missing = [name for name, executable in binaries.items() if executable is None]
    if missing:
        raise SystemExit('Install PostgreSQL server tools first: ' + ', '.join(missing))
    with TemporaryDirectory(prefix='metatables-postgres-', dir='/tmp') as directory:
        root = Path(directory)
        data = root / 'data'
        sockets = root / 'sockets'
        sockets.mkdir()
        subprocess.run([binaries['initdb'], '-D', str(data), '-U', 'postgres', '-A', 'trust', '--no-locale'], check=True, stdout=subprocess.DEVNULL)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]
        # A collision causes startup to fail; it never connects to a different cluster.
        started = False
        try:
            subprocess.run([binaries['pg_ctl'], '-D', str(data), '-l', str(root / 'server.log'), '-w', 'start', '-o', f'-h 127.0.0.1 -p {port} -k {sockets}'], check=True)
            started = True
            for database in ('metatables_test_catalog', 'metatables_test_physical'):
                subprocess.run([binaries['createdb'], '-h', '127.0.0.1', '-p', str(port), '-U', 'postgres', database], check=True)
            catalog = f'postgresql://postgres@127.0.0.1:{port}/metatables_test_catalog'
            physical = f'postgresql://postgres@127.0.0.1:{port}/metatables_test_physical'
            env = dict(os.environ, METATABLES_TEST_CATALOG_URL=catalog,
                       METATABLES_TEST_PHYSICAL_URL=physical)
            migrate = """import os
from metatables.api.backend.persistence.database import create_catalog_engine, upgrade_catalog
engine = create_catalog_engine(os.environ['METATABLES_TEST_CATALOG_URL'])
upgrade_catalog(engine)
engine.dispose()
"""
            subprocess.run([sys.executable, '-c', migrate], env=env, cwd=PROJECT, check=True)
            args = sys.argv[1:] or ['-q']
            return subprocess.run([sys.executable, '-m', 'pytest', *args], env=env, cwd=PROJECT).returncode
        finally:
            if started:
                subprocess.run([binaries['pg_ctl'], '-D', str(data), '-w', 'stop', '-m', 'fast'], check=True)


if __name__ == '__main__':
    raise SystemExit(main())
