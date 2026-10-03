"""Explicit local project configuration; initialization never touches a database."""

import os
import tempfile
from pathlib import Path

import yaml

from metatables.local_connection import project_root


def init_local(configuration: Path | None) -> Path:
    from metatables.api.app.configuration import DeploymentConfiguration

    root = project_root()
    path = (configuration or root / 'configuration.yaml').resolve()
    try:
        values = yaml.safe_load(path.read_text()) if path.exists() else {}
    except yaml.YAMLError as exc:
        raise RuntimeError(f'Invalid deployment configuration: {path}') from exc
    if not isinstance(values, dict):
        raise RuntimeError('configuration.yaml must contain a mapping.')
    DeploymentConfiguration.model_validate(values)
    updated = dict(values, local_mode_available=True)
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
