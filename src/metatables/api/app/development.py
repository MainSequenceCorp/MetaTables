"""One API worker at a time, supervised independently of the Vite process."""

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from metatables.api.app.configuration import DeploymentConfiguration
from metatables.api.app.runtime_control import RuntimeControl, write_state


def worker_process_env(source, mode):
    values = dict(source)
    values.pop("METATABLES_LOCAL_RUNTIME", None)
    for name in ("METATABLES_LOCAL_BIND_HOST", "METATABLES_LOCAL_BIND_PORT",
                 "METATABLES_LOCAL_LISTENER_FD", "METATABLES_LOCAL_ALLOWED_ORIGINS"):
        values.pop(name, None)
    for name in ("METATABLES_CATALOG_DATABASE_URL", "METATABLES_LOCAL_TABLES_FILE", "METATABLES_DATA_SOURCE_UID"):
        if values.get(name):
            raise RuntimeError("Separate catalog/table overrides are retired. Configure the runtime DataSource in Settings.")
    if mode != "local":
        for name in tuple(values):
            if name.startswith("METATABLES_LOCAL_"):
                values.pop(name)
    return values


class DevelopmentSupervisor:
    def __init__(self, *, project_dir, configuration, process_env, listener,
                 token, admin_port, mode=None):
        self.project_dir = Path(project_dir)
        self.configuration = Path(configuration).resolve()
        DeploymentConfiguration.load(self.configuration).require_development()
        self.process_env = dict(process_env)
        self.listener = listener
        self.token = token
        self.admin_port = admin_port
        self.selection = self.project_dir / ".local/runtime-selection.json"
        self.selection.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        saved = json.loads(self.selection.read_text()) if self.selection.exists() else {}
        self.mode = mode or saved.get("mode", "local")
        if self.mode not in {"local", "hosted"}:
            raise RuntimeError("Invalid saved runtime selection; expected local or hosted.")
        self.temporary = TemporaryDirectory(prefix="metatables-runtime-")
        self.directory = Path(self.temporary.name)
        self.child = None
        self.previous = None
        self.ready = False
        self.rolling_back = False
        try:
            self.start(self.mode)
        except BaseException:
            self.close()
            raise

    def start(self, mode, *, error=None):
        DeploymentConfiguration.load(self.configuration).require_development()
        self.mode, self.ready = mode, False
        for name in ("ready.json", "request.json"):
            (self.directory / name).unlink(missing_ok=True)
        read_fd, write_fd = os.pipe()
        bootstrap = {
            "mode": mode, "configuration": str(self.configuration),
            "directory": str(self.directory), "token": self.token,
            "listener_fd": self.listener.fileno(), "admin_port": self.admin_port,
            "error": error,
        }
        try:
            with os.fdopen(write_fd, "w") as stream:
                json.dump(bootstrap, stream)
            self.child = subprocess.Popen(
                [sys.executable, "-m", "metatables.api.app.development", "--bootstrap-fd", str(read_fd)],
                cwd=self.project_dir, env=worker_process_env(self.process_env, mode),
                pass_fds=(read_fd, self.listener.fileno()),
            )
        finally:
            os.close(read_fd)
        # A developer paused at a startup breakpoint must not lose the worker.
        self.deadline = None if sys.gettrace() is not None else time.monotonic() + 45

    def poll(self):
        ready_file = self.directory / "ready.json"
        if not self.ready and ready_file.exists():
            ready = json.loads(ready_file.read_text())
            if ready.get("mode") != self.mode:
                raise RuntimeError("Worker readiness does not match its selected runtime.")
            self.ready = True
            self.previous = self.mode
            self.rolling_back = False
            write_state(self.selection, {"mode": self.mode})
            print(f"MetaTables runtime ready: {self.mode}", flush=True)
        code = self.child.poll()
        if code is None and not self.ready and self.deadline is not None and time.monotonic() > self.deadline:
            self.stop_worker()
            code = 1
        if code is None:
            return None
        request_file = self.directory / "request.json"
        if self.ready and request_file.exists():
            mode = json.loads(request_file.read_text()).get("mode")
            if mode not in {"local", "hosted"}:
                return 1
            self.start(mode)
            return None
        if not self.ready and self.previous and not self.rolling_back:
            self.rolling_back = True
            self.start(self.previous, error="The requested runtime failed to start. The previous mode was restored; check the API launch log.")
            return None
        return code or (0 if self.ready else 1)

    def stop_worker(self):
        if self.child is not None and self.child.poll() is None:
            self.child.terminate()
            try:
                self.child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait()

    def close(self):
        self.stop_worker()
        self.temporary.cleanup()


def run_worker(bootstrap):
    import uvicorn

    from metatables.api.app.main import create_app
    from metatables.api.app.runtime import RuntimeConfig

    path = Path(bootstrap["configuration"])
    DeploymentConfiguration.load(path).require_development()
    mode = bootstrap["mode"]
    if mode not in {"local", "hosted"}:
        raise RuntimeError("Invalid runtime mode.")
    with socket.socket(fileno=bootstrap["listener_fd"]) as listener:
        host, port = listener.getsockname()[:2]
        transport = dict(os.environ, METATABLES_LOCAL_BIND_HOST=host,
                         METATABLES_LOCAL_BIND_PORT=str(port),
                         METATABLES_LOCAL_LISTENER_FD=str(listener.fileno()),
                         METATABLES_LOCAL_TOKEN=bootstrap["token"],
                         METATABLES_LOCAL_ALLOWED_ORIGINS=f"http://127.0.0.1:{bootstrap['admin_port']}")
        config = RuntimeConfig.from_environment(transport, local_mode=mode == "local",
                                               developer_mode=True, configuration_path=path)
        app = create_app(config)
        server = uvicorn.Server(uvicorn.Config(app, proxy_headers=False, timeout_graceful_shutdown=8))
        app.state.runtime_control = RuntimeControl(Path(bootstrap["directory"]), path,
                                                  lambda: setattr(server, "should_exit", True),
                                                  error=bootstrap.get("error"))
        server.run(sockets=[listener])
        return 0 if server.started else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--bootstrap-fd", type=int)
    group.add_argument("--hosted-listener-fd", type=int)
    parser.add_argument("--configuration", type=Path)
    args = parser.parse_args()
    if args.hosted_listener_fd is not None:
        import uvicorn

        from metatables.api.app.main import create_app
        from metatables.api.app.runtime import RuntimeConfig
        DeploymentConfiguration.load(args.configuration)
        app = create_app(RuntimeConfig(local_mode=False, configuration_path=args.configuration))
        server = uvicorn.Server(uvicorn.Config(app, proxy_headers=False))
        with socket.socket(fileno=args.hosted_listener_fd) as listener:
            server.run(sockets=[listener])
        raise SystemExit(0 if server.started else 1)
    with os.fdopen(args.bootstrap_fd) as stream:
        bootstrap = json.load(stream)
    raise SystemExit(run_worker(bootstrap))
