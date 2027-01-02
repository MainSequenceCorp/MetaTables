"""Install an immutable Admin source once; reuse it across consuming projects."""

import hashlib
import io
import json
import shutil
import subprocess
import tarfile
import tempfile
import urllib.error
import urllib.request
from contextlib import contextmanager
from importlib.resources import files
from pathlib import Path, PurePosixPath

from platformdirs import user_data_path

from metatables.local.files import process_lock, write_private_json


def source_spec() -> dict:
    return json.loads(files('metatables').joinpath('_admin_source.json').read_text())


def node_version() -> str:
    if not shutil.which('node') or not shutil.which('npm'):
        raise RuntimeError('Install Node.js 22.12+ (or 20.19+) with npm to run Admin.')
    version = subprocess.check_output(['node', '--version'], text=True).strip().lstrip('v')
    major, minor, *_ = map(int, version.split('.'))
    if not (major == 20 and minor >= 19 or major == 22 and minor >= 12 or major > 22):
        raise RuntimeError('Admin requires Node.js 22.12+ (or 20.19+).')
    return version


def download_source(spec: dict) -> bytes:
    url = f"https://api.github.com/repos/{spec['repository']}/tarball/{spec['revision']}"
    request = urllib.request.Request(url, headers={'User-Agent': 'MetaTables-local-installer'})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read(50 * 1024 * 1024 + 1)
    except urllib.error.HTTPError as exc:
        if exc.code not in (401, 403, 404) or not shutil.which('gh'):
            raise RuntimeError('Admin source is unavailable. Check repository access or use --admin-path with an existing checkout.') from exc
        # Use only an existing gh session. Never expose its token or stderr.
        result = subprocess.run(['gh', 'api', f"repos/{spec['repository']}/tarball/{spec['revision']}"], capture_output=True, timeout=60)
        if result.returncode:
            raise RuntimeError('Admin download requires repository access. Sign in with gh auth login or use --admin-path.')
        return result.stdout
    except OSError as error:
        raise RuntimeError('Could not download Admin. Check network access or use --admin-path.') from error


def _tree_digest(hashes: dict) -> str:
    return hashlib.sha256(json.dumps(hashes, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read(path: Path) -> dict:
    try:
        result = json.loads(path.read_text())
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError):
        return {}


def _source_ready(destination: Path, spec: dict) -> bool:
    if not destination.exists():
        return False
    state = _read(destination / '.metatables-source.json')
    hashes = state.get('files', {})
    # The revision and digest identify the source; the repository only says where it was downloaded from.
    same_source = state.get('spec', {}).get('revision') == spec['revision']
    valid = same_source and hashes and _tree_digest(hashes) == spec['tree_sha256'] and all(
        not (destination / name).is_symlink() and (destination / name).is_file()
        and _digest(destination / name) == digest for name, digest in hashes.items()
        # Each SDK's npm postinstall rewrites its skill provenance; it is not frontend code.
        if not PurePosixPath(name).full_match('.agents/skills/*/PINNED_FROM.txt')
    )
    if not valid:
        raise RuntimeError(f'Admin source is incomplete or modified at {destination}. Stop launches using it, then run metatables admin repair.')
    return True


def _install_source(destination: Path, spec: dict) -> None:
    payload = download_source(spec)
    if len(payload) > 50 * 1024 * 1024:
        raise RuntimeError('Admin archive integrity check failed; no installation was published.')
    with tempfile.TemporaryDirectory(prefix='.admin-download-', dir=destination.parent) as temporary:
        stage = Path(temporary) / 'source'
        stage.mkdir()
        try:
            archive = tarfile.open(fileobj=io.BytesIO(payload), mode='r:gz')
        except tarfile.TarError as exc:
            raise RuntimeError('Admin archive integrity check failed; no installation was published.') from exc
        with archive:
            members = archive.getmembers()
            roots = {Path(member.name).parts[0] for member in members if member.name}
            if len(roots) != 1 or sum(member.size for member in members) > 200 * 1024 * 1024:
                raise RuntimeError('Invalid Admin archive layout.')
            for member in members:
                parts = Path(member.name).parts
                if Path(member.name).is_absolute() or '..' in parts or not (member.isdir() or member.isfile()):
                    raise RuntimeError('Unsafe Admin archive entry.')
                relative = Path(*parts[1:])
                if not parts[1:]:
                    continue
                target = stage / relative
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.extractfile(member) as stream:
                        target.write_bytes(stream.read())
        for required in ('package.json', 'package-lock.json', 'vite.config.ts'):
            if not (stage / required).is_file():
                raise RuntimeError(f'Admin archive is missing {required}.')
        hashes = {p.relative_to(stage).as_posix(): _digest(p) for p in stage.rglob('*') if p.is_file()}
        if _tree_digest(hashes) != spec['tree_sha256']:
            raise RuntimeError('Admin source integrity check failed; no installation was published.')
        write_private_json(stage / '.metatables-source.json', {'spec': spec, 'files': hashes})
        stage.rename(destination)


def _dependencies_ready(destination: Path, node: str) -> bool:
    expected = {'lockfile': _digest(destination / 'package-lock.json'), 'node': node}
    return (_read(destination / '.metatables-dependencies.json') == expected
            and (destination / 'node_modules/vite/bin/vite.js').is_file()
            and (destination / 'node_modules/.package-lock.json').is_file())


def _install_dependencies(destination: Path, node: str) -> None:
    marker = destination / '.metatables-dependencies.json'
    marker.unlink(missing_ok=True)
    result = subprocess.run(['npm', 'ci', '--no-audit', '--no-fund'], cwd=destination)
    if result.returncode:
        raise RuntimeError('Admin npm ci failed. Rerun serve to retry dependencies; downloaded source is retained.')
    write_private_json(marker, {'lockfile': _digest(destination / 'package-lock.json'), 'node': node})
    if not _dependencies_ready(destination, node):
        marker.unlink(missing_ok=True)
        raise RuntimeError('Admin dependency installation is incomplete; rerun serve to retry.')


def installation_path() -> Path:
    return user_data_path('metatables', appauthor=False) / 'admin' / source_spec()['revision']


@contextmanager
def admin_installation(path: Path | None = None):
    """Hold a shared lease while Vite runs; dependency repair needs exclusivity."""
    node = node_version()
    if path is not None:
        destination = path.expanduser().resolve()
        if not all((destination / name).is_file() for name in ('package.json', 'vite.config.ts', 'node_modules/vite/bin/vite.js')):
            raise RuntimeError(f'Admin checkout is not ready at {destination}. Run npm ci in that checkout first.')
        yield destination
        return
    spec = source_spec()
    destination = installation_path()
    prepare = destination.parent / f".{spec['revision']}.prepare.lock"
    lease = destination.parent / f".{spec['revision']}.use.lock"
    # Recheck under the preparation lock; a concurrent launcher may just have completed it.
    with process_lock(prepare, timeout=300):
        ready = _source_ready(destination, spec)
        if not ready or not _dependencies_ready(destination, node):
            with process_lock(lease):
                if not ready:
                    print(f"Downloading Admin {spec['revision'][:12]}…", flush=True)
                    _install_source(destination, spec)
                print('Preparing Admin dependencies…', flush=True)
                _install_dependencies(destination, node)
        retained = process_lock(lease, shared=True)
        retained.__enter__()
    try:
        yield destination
    finally:
        retained.__exit__(None, None, None)


def repair_admin() -> Path:
    """Explicitly stage a replacement while protecting active launchers."""
    node, spec = node_version(), source_spec()
    destination = installation_path()
    with process_lock(destination.parent / f".{spec['revision']}.prepare.lock", timeout=300):
        with process_lock(destination.parent / f".{spec['revision']}.use.lock"):
            with tempfile.TemporaryDirectory(prefix='.admin-repair-', dir=destination.parent) as temporary:
                replacement = Path(temporary) / 'replacement'
                _install_source(replacement, spec)
                _install_dependencies(replacement, node)
                if destination.exists():
                    destination.rename(Path(temporary) / 'previous')
                try:
                    replacement.rename(destination)
                except OSError:
                    previous = Path(temporary) / 'previous'
                    if previous.exists():
                        previous.rename(destination)
                    raise
    return destination
