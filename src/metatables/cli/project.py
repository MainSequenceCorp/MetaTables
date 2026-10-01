"""Explicit local project configuration; initialization never touches a database."""

import os
import tempfile
from pathlib import Path

import yaml

from metatables.local_connection import project_root


def init_local(configuration: Path | None, providers: list[str]) -> Path:
    from api.app.configuration import DeploymentConfiguration

    root = project_root()
    path = (configuration or root / 'configuration.yaml').resolve()
    try:
        values = yaml.safe_load(path.read_text()) if path.exists() else {}
    except yaml.YAMLError:
        raise RuntimeError(f'Invalid deployment configuration: {path}') from None
    if not isinstance(values, dict):
        raise RuntimeError('configuration.yaml must contain a mapping.')
    DeploymentConfiguration.model_validate(values)
    updated = dict(values, local_mode_available=True)
    approved = dict(updated.get('application_migration_providers', {}))
    for value in providers:
        alias, separator, reference = value.partition('=')
        if not separator or not alias or ':' not in reference or ':' in alias:
            raise RuntimeError('Use --provider alias=package.migrations:migration.')
        if alias in approved and approved[alias] != reference:
            raise RuntimeError(f'Provider {alias!r} already has a different reference. Edit configuration.yaml explicitly.')
        approved[alias] = reference
    if providers:
        updated['application_migration_providers'] = approved
    DeploymentConfiguration.model_validate(updated)
    if values != updated or not path.exists():
        # Preserve existing settings. Avoid rewriting an already initialized file.
        descriptor, temporary = tempfile.mkstemp(prefix='.configuration-', dir=path.parent)
        try:
            if path.exists():
                os.fchmod(descriptor, path.stat().st_mode & 0o777)
            with os.fdopen(descriptor, 'w') as stream:
                yaml.safe_dump(updated, stream, sort_keys=False)
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
    ignore = root / '.gitignore'
    lines = ignore.read_text().splitlines() if ignore.exists() else []
    if '.local/' not in lines and '/.local/' not in lines:
        with ignore.open('a') as stream:
            stream.write('\n# Private MetaTables launcher connection\n/.local/\n')
    return path
