"""Shared installed-package orchestration for CLI and VS Code local services."""

from __future__ import annotations

import argparse
import os
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import time
import webbrowser
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Mapping
from urllib.request import urlopen

VITE_PROCESS_ENV = frozenset(
    {"PATH", "HOME", "USER", "SHELL", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "TERM"}
)
# Token variables the SDK reads. The API process never inherits them when it
# uses the saved session: a copy would win over the session and could expire.
SDK_TOKEN_VARIABLES = (
    "MAINSEQUENCE_ACCESS_TOKEN",
    "MAINSEQUENCE_REFRESH_TOKEN",
    "MAIN_SEQUENCE_USER_TOKEN",
    "MAIN_SEQUENCE_REFRESH_TOKEN",
)
_EXPORT_START = "# BEGIN MAINSEQUENCE AUTH (managed by VS Code)"
_EXPORT_END = "# END MAINSEQUENCE AUTH"
_EXPORT_KEYS = frozenset({"MAINSEQUENCE_ENDPOINT", "MAINSEQUENCE_ACCESS_TOKEN", "MAINSEQUENCE_REFRESH_TOKEN"})


def _extension_export(env_path: Path) -> dict[str, str]:
    """Return the session values the VS Code extension exported into a checkout `.env`."""
    # Both extension export formats use these canonical values. Prefer the
    # managed block when present; older exports have no comment markers.
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        lines = []
    if lines.count(_EXPORT_START) == 1 and lines.count(_EXPORT_END) == 1 and lines.index(_EXPORT_START) < lines.index(_EXPORT_END):
        lines = lines[lines.index(_EXPORT_START) + 1:lines.index(_EXPORT_END)]
    elif _EXPORT_START in lines or _EXPORT_END in lines:
        raise RuntimeError(f"Malformed Main Sequence auth block in {env_path}. Refresh the backend repository's tokens in the extension.")
    values: dict[str, str] = {}
    for line in lines:
        assignment = line.strip()
        if assignment.startswith("export "):
            assignment = assignment[7:].lstrip()
        name, separator, value = assignment.partition("=")
        name = name.strip()
        if separator and name in _EXPORT_KEYS:
            try:
                parts = shlex.split(value, comments=True)
            except ValueError:
                parts = []
            values[name] = parts[0] if len(parts) == 1 else ""
    return {name: value for name, value in values.items() if value}


def sdk_session_environment(source: str = "cli", *, project_dir: Path | None = None) -> dict[str, str]:
    """Select the developer's SDK session before SDK model imports.

    The Main Sequence CLI and the VS Code extension share one saved session per
    backend in the machine's credential store. When it holds a session for the
    selected backend, the API process gets only that backend and reads the
    session itself, so it never runs on a token copy that can expire. Tokens
    are passed only on a machine without that session: the extension's `.env`
    export (its fallback without a credential store) for `vscode`, credentials
    already set in this environment for `cli`.
    """
    if os.environ.get("MAINSEQUENCE_AUTH_MODE", "").strip() == "runtime_credential":
        raise RuntimeError("Local debugging requires a developer SDK login, not runtime credentials.")
    import mainsequence.cli.config as config

    if source == "vscode":
        if project_dir is None:
            raise RuntimeError("The VS Code session requires the backend checkout directory.")
        env_path = project_dir / ".env"
        values = _extension_export(env_path)
        endpoint = config.normalize_backend_url(values.get("MAINSEQUENCE_ENDPOINT") or config.backend_url())
        if endpoint and config.stored_session_available(endpoint):
            return {"MAINSEQUENCE_AUTH_MODE": "jwt", "MAINSEQUENCE_ENDPOINT": endpoint}
        missing = [name for name in ("MAINSEQUENCE_ACCESS_TOKEN", "MAINSEQUENCE_REFRESH_TOKEN") if not values.get(name)]
        if missing:
            raise RuntimeError(
                f"No saved SDK session for {endpoint or 'the configured backend'}, and {env_path} "
                f"holds no exported session (missing {', '.join(missing)}). Run 'mainsequence login' "
                "with the backend .venv, or sign in from the Main Sequence extension."
            )
        tokens = {"access": values["MAINSEQUENCE_ACCESS_TOKEN"], "refresh": values["MAINSEQUENCE_REFRESH_TOKEN"]}
    elif source == "cli":
        endpoint = config.backend_url()
        if endpoint and config.stored_session_available(endpoint):
            return {"MAINSEQUENCE_AUTH_MODE": "jwt", "MAINSEQUENCE_ENDPOINT": endpoint}
        tokens = config.get_tokens()
        if not tokens.get("access"):
            raise RuntimeError("No saved SDK session. Run 'mainsequence login' with the backend .venv first.")
    else:
        raise RuntimeError("Unknown SDK session source. Select vscode or cli.")
    if not endpoint:
        raise RuntimeError("The selected SDK session has no configured Main Sequence backend.")
    return {
        "MAINSEQUENCE_AUTH_MODE": "jwt",
        "MAINSEQUENCE_ENDPOINT": endpoint,
        "MAINSEQUENCE_ACCESS_TOKEN": str(tokens["access"]),
        "MAINSEQUENCE_REFRESH_TOKEN": str(tokens.get("refresh") or ""),
    }


def vite_environment(source: Mapping[str, str], *, token: str, port: int) -> dict[str, str]:
    values = {name: value for name, value in source.items() if name in VITE_PROCESS_ENV}
    values.update(
        {
            "METATABLES_LOCAL_TOKEN": token,
            "METATABLES_API_TARGET": f"http://127.0.0.1:{port}",
        }
    )
    return values


def api_environment(source: Mapping[str, str], *, runtime: str, **_transport) -> dict[str, str]:
    """Mode is an explicit worker argument; environment carries private inputs only."""
    from metatables.api.app.development import worker_process_env
    return worker_process_env(source, runtime)


def check_ports(ports: list[int]) -> None:
    if os.name != 'posix':
        raise RuntimeError('The local process launcher currently requires macOS or Linux.')
    if len(ports) != len(set(ports)):
        raise RuntimeError('The API and Admin ports must be different.')
    for port in ports:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(('127.0.0.1', port))
            except OSError as exc:
                raise RuntimeError(f'Loopback port {port} is unavailable. Choose another --port or --admin-port.') from exc


def _stop(signum: int, frame: object) -> None:
    raise KeyboardInterrupt


def report_running(values: Mapping, *, admin: bool, open_browser: bool = False) -> None:
    """Every project shares the laptop's one local API; never start a second one."""
    print(f"MetaTables API already running: {values['api_url']}", flush=True)
    if values.get("admin_port"):
        admin_url = f"http://127.0.0.1:{values['admin_port']}"
        print(f"Admin: {admin_url}", flush=True)
        if admin and open_browser:
            webbrowser.open(admin_url)
    elif admin:
        print("Admin is not running with it; restart that launcher with --admin.", flush=True)


def main(*, admin_dir: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-port", type=int, default=18473)
    parser.add_argument("--admin-port", type=int, default=19473)
    parser.add_argument("--backend-dir", type=Path, required=True)
    parser.add_argument("--runtime", choices=("local", "hosted"), default=None)
    parser.add_argument("--configuration", type=Path)
    parser.add_argument("--sdk-session-source", choices=("vscode", "cli"), default="cli")
    args = parser.parse_args()
    return launch(project_dir=args.backend_dir, admin_dir=admin_dir, api_port=args.api_port,
                  admin_port=args.admin_port, mode=args.runtime, configuration=args.configuration,
                  sdk_session_source=args.sdk_session_source)


def launch(*, project_dir: Path, admin_dir: Path | None = None, api_port: int = 18473,
           admin_port: int = 19473, mode: str | None = "local", configuration: Path | None = None,
           sdk_session_source: str = "cli", open_browser: bool = False) -> int:
    args = SimpleNamespace(api_port=api_port, admin_port=admin_port, runtime=mode,
                           configuration=configuration, sdk_session_source=sdk_session_source)
    if not 1 <= args.api_port <= 65535:
        raise RuntimeError("--api-port must be between 1 and 65535")
    if not 1 <= args.admin_port <= 65535:
        raise RuntimeError("--admin-port must be between 1 and 65535")
    if admin_dir and args.api_port == args.admin_port:
        raise RuntimeError("--api-port and --admin-port must be different")
    project_dir = project_dir.resolve()
    vite_entrypoint = admin_dir / "node_modules/vite/bin/vite.js" if admin_dir else None
    if vite_entrypoint and not vite_entrypoint.is_file():
        raise RuntimeError("Run npm ci in metatablesadmin before launching")
    from metatables.api.app.configuration import DeploymentConfiguration
    configuration = (args.configuration or project_dir / "configuration.yaml").resolve()
    default_missing = args.configuration is None and not configuration.exists()
    try:
        deployment = DeploymentConfiguration() if default_missing else DeploymentConfiguration.load(configuration)
        if args.runtime == "local":
            deployment.require_development()
    except RuntimeError as exc:
        print(f"MetaTables launch failed: {exc}", file=sys.stderr, flush=True)
        return 1
    print(
        "Launch configuration:\n"
        f"  API runtime:   {args.runtime or ('saved selection / local' if deployment.local_mode_available else 'hosted')}\n"
        f"  MetaTables API: http://127.0.0.1:{args.api_port} (port {args.api_port})\n"
        + (f"  Vite admin:    http://127.0.0.1:{args.admin_port} (port {args.admin_port})" if admin_dir else "  Admin: disabled"),
        flush=True,
    )
    source = os.environ.copy()
    if deployment.local_mode_available:
        try:
            sdk_session = sdk_session_environment(args.sdk_session_source, project_dir=project_dir)
        except RuntimeError as exc:
            print(f"MetaTables launch failed: {exc}", file=sys.stderr, flush=True)
            return 1
        for name in SDK_TOKEN_VARIABLES:
            source.pop(name, None)
        source.update(sdk_session)
        credentials = "exported tokens" if "MAINSEQUENCE_ACCESS_TOKEN" in sdk_session else "saved session"
        print(f"SDK session source: {args.sdk_session_source}; platform: {sdk_session['MAINSEQUENCE_ENDPOINT']}; "
              f"credentials: {credentials}", flush=True)
    from metatables.local_connection import running_server
    from metatables.local_files import local_storage_root, process_lock
    running = running_server()
    if running is not None:
        report_running(running, admin=admin_dir is not None, open_browser=open_browser)
        return 0
    with ExitStack() as lifetime:
        lifetime.enter_context(process_lock(local_storage_root() / 'launcher.lock'))
        return _run_services(args, project_dir, admin_dir, vite_entrypoint, configuration,
                             default_missing, deployment, source, open_browser)


def _run_services(args, project_dir, admin_dir, vite_entrypoint, configuration,
                  default_missing, deployment, source, open_browser):
    from metatables.api.app.development import DevelopmentSupervisor
    from metatables.local_connection import server_file
    connection = server_file()
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        listener.bind(("127.0.0.1", args.api_port))
        listener.listen(128)
    except OSError as exc:
        listener.close()
        print(f"MetaTables launch failed: API port {args.api_port}: {exc.strerror}. "
              "Choose another API port (--port in the CLI).", file=sys.stderr, flush=True)
        return 1
    token = secrets.token_urlsafe(48) if deployment.local_mode_available else ""
    vite_env = vite_environment(os.environ, token=token, port=args.api_port)
    supervisor = None
    client_launch = None
    children: list[subprocess.Popen[bytes]] = []
    failed = False
    previous_handler = signal.signal(signal.SIGTERM, _stop)
    try:
        if deployment.local_mode_available:
            from metatables.local_connection import publish_development_client
            client_launch = publish_development_client(connection, port=args.api_port, token=token,
                                                       admin_port=args.admin_port if admin_dir else None)
            supervisor = DevelopmentSupervisor(project_dir=project_dir, configuration=configuration,
                process_env=source, listener=listener, token=token, admin_port=args.admin_port,
                mode=args.runtime)
        else:
            config_args = [] if default_missing else ["--configuration", str(configuration)]
            children.append(subprocess.Popen(
                [sys.executable, "-m", "metatables.api.app.development", "--hosted-listener-fd",
                 str(listener.fileno()), *config_args], cwd=project_dir,
                env=api_environment(source, runtime="hosted"), pass_fds=(listener.fileno(),)))
        if admin_dir:
            children.append(subprocess.Popen(
            ["node", str(vite_entrypoint), "--host", "127.0.0.1", "--port",
             str(args.admin_port), "--strictPort"], cwd=admin_dir, env=vite_env))
        opened = False
        deadline = time.monotonic() + 60
        while all(child.poll() is None for child in children):
            if supervisor is not None:
                code = supervisor.poll()
                if code is not None:
                    failed = code != 0
                    break
            api_ready = supervisor is not None and supervisor.ready
            if admin_dir and api_ready and not opened:
                try:
                    with urlopen(f'http://127.0.0.1:{args.admin_port}/', timeout=0.5) as response:
                        ready = response.status == 200
                except OSError:
                    ready = False
                if ready:
                    opened = True
                    print(f'Admin ready: http://127.0.0.1:{args.admin_port}', flush=True)
                    if open_browser:
                        webbrowser.open(f'http://127.0.0.1:{args.admin_port}')
                elif time.monotonic() > deadline:
                    raise RuntimeError('Admin did not become ready within 60 seconds.')
            time.sleep(0.2)
        failed = failed or any(child.poll() not in (None, 0) for child in children)
    except KeyboardInterrupt:
        pass
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"MetaTables launch failed: {exc}", file=sys.stderr, flush=True)
        failed = True
    finally:
        signal.signal(signal.SIGTERM, previous_handler)
        if supervisor is not None:
            supervisor.close()
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        listener.close()
        if client_launch is not None:
            from metatables.local_connection import clear_development_client
            clear_development_client(connection, client_launch)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
