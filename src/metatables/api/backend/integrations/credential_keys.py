"""Local-only root key providers. Keys never enter public configuration or SQL."""

import base64
import json
import os
import platform
import re
import secrets
import stat
import subprocess
from pathlib import Path

from metatables.api.backend.integrations.credential_store import CredentialStoreError


def decode_key(value):
    try:
        result = base64.b64decode(value, validate=True)
        if len(result) != 32:
            raise ValueError()
        return result
    except (ValueError, TypeError) as exc:
        raise CredentialStoreError("credential_key_invalid") from exc


def key_name(catalog_uid, key_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", key_id):
        raise CredentialStoreError("credential_key_invalid")
    return f"{catalog_uid}-{key_id}"


class NativeKeyProvider:
    def __init__(self):
        self._backend = None

    def backend(self):
        if self._backend is not None:
            return self._backend
        try:
            system = platform.system()
            if system == "Darwin":
                from keyring.backends.macOS import Keyring
            elif system == "Windows":
                from keyring.backends.Windows import WinVaultKeyring as Keyring
            elif system == "Linux":
                from keyring.backends.SecretService import Keyring
                try:
                    backend = Keyring()
                    if backend.priority > 0:
                        self._backend = backend
                        return backend
                except Exception:
                    pass
                from keyring.backends.kwallet import DBusKeyring as Keyring
            else:
                raise ValueError()
            backend = Keyring()
            if backend.priority <= 0:
                raise ValueError()
            self._backend = backend
            return backend
        except Exception as exc:
            raise CredentialStoreError("credential_key_provider_unavailable") from exc

    def load(self, catalog_uid, key_id):
        name = key_name(catalog_uid, key_id)
        try:
            value = self.backend().get_password("MetaTables credentials", name)
        except CredentialStoreError:
            raise
        except Exception as exc:
            raise CredentialStoreError("credential_key_unavailable") from exc
        if value is None:
            raise CredentialStoreError("credential_key_unavailable")
        return decode_key(value)

    def provision(self, catalog_uid, key_id):
        name = key_name(catalog_uid, key_id)
        try:
            backend = self.backend()
            value = backend.get_password("MetaTables credentials", name)
            if value is None:
                value = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
                backend.set_password("MetaTables credentials", name, value)
            return decode_key(value)
        except CredentialStoreError:
            raise
        except Exception as exc:
            raise CredentialStoreError("credential_key_unavailable") from exc


def _windows_private(path, *, create=False):
    """Apply/check account-only Windows ACLs, including inherited permissions."""
    try:
        sid = subprocess.check_output(["whoami", "/user", "/fo", "csv", "/nh"], text=True).strip().split(",")[-1].strip('"')
        if create:
            subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(F)"], check=True, capture_output=True)
        # The fixed script reads a data-only path; command text never includes it.
        command = "$ErrorActionPreference='Stop'; $a=Get-Acl -LiteralPath $env:METATABLES_KEY_ACL_TARGET; @($a.Access | ForEach-Object { @{ sid=$_.IdentityReference.Translate([System.Security.Principal.SecurityIdentifier]).Value; type=$_.AccessControlType.ToString() } }) | ConvertTo-Json -Compress"
        encoded = base64.b64encode(command.encode("utf-16-le")).decode("ascii")
        entries = json.loads(subprocess.check_output(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            env=os.environ | {"METATABLES_KEY_ACL_TARGET": str(path)}, text=True))
        if isinstance(entries, dict):
            entries = [entries]
        if not entries or any(e["type"] == "Allow" and e["sid"] not in {sid, "S-1-5-18"} for e in entries):
            raise ValueError()
    except Exception as exc:
        raise CredentialStoreError("credential_key_file_unprotected") from exc


class FileKeyProvider:
    """One protected file per catalog/key ID; supports injected secret volumes."""

    def __init__(self, directory: Path):
        self.directory = Path(directory).expanduser().absolute()

    def path(self, catalog_uid, key_id):
        return self.directory / (key_name(catalog_uid, key_id) + ".key")

    def load(self, catalog_uid, key_id):
        path = self.path(catalog_uid, key_id)
        try:
            if path.is_symlink():
                raise CredentialStoreError("credential_key_file_unprotected")
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise CredentialStoreError("credential_key_file_unprotected")
                if os.name == "nt":
                    _windows_private(path)
                elif info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
                    raise CredentialStoreError("credential_key_file_unprotected")
                return decode_key(stream.read(256).strip())
        except CredentialStoreError:
            raise
        except OSError as exc:
            raise CredentialStoreError("credential_key_unavailable") from exc

    def provision(self, catalog_uid, key_id):
        path = self.path(catalog_uid, key_id)
        if path.exists():
            return self.load(catalog_uid, key_id)
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            key = secrets.token_bytes(32)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "wb") as stream:
                if os.name == "nt":
                    _windows_private(path, create=True)
                stream.write(base64.b64encode(key) + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
            return self.load(catalog_uid, key_id)
        except FileExistsError:
            return self.load(catalog_uid, key_id)
        except CredentialStoreError:
            raise
        except OSError as exc:
            raise CredentialStoreError("credential_key_unavailable") from exc


def key_provider(settings, base_directory):
    """Select approved local key transport once at composition."""
    if settings.provider == "native":
        return NativeKeyProvider()
    if settings.key_directory is None:
        raise RuntimeError("local_credentials.key_directory is required for the file provider.")
    directory = settings.key_directory.expanduser()
    if not directory.is_absolute():
        directory = Path(base_directory) / directory
    return FileKeyProvider(directory)
