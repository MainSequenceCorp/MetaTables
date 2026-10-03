"""The local API worker, supervised independently of the Vite process.

The developer launcher is always Local: it never switches to a hosted runtime.
"""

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
from metatables.api.app.runtime_control import RuntimeControl


def worker_process_env(source):
    values = dict(source)
    values.pop("METATABLES_LOCAL_RUNTIME", None)
    for name in ("METATABLES_LOCAL_BIND_HOST", "METATABLES_LOCAL_BIND_PORT",
                 "METATABLES_LOCAL_LISTENER_FD", "METATABLES_LOCAL_ALLOWED_ORIGINS"):
        values.pop(name, None)
    for name in ("METATABLES_CATALOG_DATABASE_URL", "METATABLES_LOCAL_TABLES_FILE", "METATABLES_DATA_SOURCE_UID"):
        if values.get(name):
            raise RuntimeError("Separate catalog/table overrides are retired. Configure the runtime DataSource in Settings.")
    return values


class DevelopmentSupervisor:
    def __init__(self, *, project_dir, configuration, process_env, listener,
                 token, admin_port):
        self.project_dir = Path(project_dir)
        self.configuration = Path(configuration).resolve()
        DeploymentConfiguration.load(self.configuration).require_development()
        self.process_env = dict(process_env)
        self.listener = listener
        self.token = token
        self.admin_port = admin_port
        self.temporary = TemporaryDirectory(prefix="metatables-runtime-")
        self.directory = Path(self.temporary.name)
        self.child = None
        self.ready = False
        try:
            self.start()
        except BaseException:
            self.close()
            raise

    def start(self):
        read_fd, write_fd = os.pipe()
        bootstrap = {
            "configuration": str(self.configuration),
            "directory": str(self.directory), "token": self.token,
            "listener_fd": self.listener.fileno(), "admin_port": self.admin_port,
        }
        try:
            with os.fdopen(write_fd, "w") as stream:
                json.dump(bootstrap, stream)
            self.child = subprocess.Popen(
                [sys.executable, "-m", "metatables.api.app.development", "--bootstrap-fd", str(read_fd)],
                cwd=self.project_dir, env=worker_process_env(self.process_env),
                pass_fds=(read_fd, self.listener.fileno()),
            )
        finally:
            os.close(read_fd)
        # A developer paused at a startup breakpoint must not lose the worker.
        self.deadline = None if sys.gettrace() is not None else time.monotonic() + 45

    def poll(self):
        if not self.ready and (self.directory / "ready.json").exists():
            self.ready = True
            print("MetaTables runtime ready: local", flush=True)
        code = self.child.poll()
        if code is None and not self.ready and self.deadline is not None and time.monotonic() > self.deadline:
            self.stop_worker()
            code = 1
        if code is None:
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
    with socket.socket(fileno=bootstrap["listener_fd"]) as listener:
        host, port = listener.getsockname()[:2]
        transport = dict(os.environ, METATABLES_LOCAL_BIND_HOST=host,
                         METATABLES_LOCAL_BIND_PORT=str(port),
                         METATABLES_LOCAL_LISTENER_FD=str(listener.fileno()),
                         METATABLES_LOCAL_TOKEN=bootstrap["token"],
                         METATABLES_LOCAL_ALLOWED_ORIGINS=f"http://127.0.0.1:{bootstrap['admin_port']}")
        config = RuntimeConfig.from_environment(transport, local_mode=True,
                                               developer_mode=True, configuration_path=path)
        app = create_app(config)
        server = uvicorn.Server(uvicorn.Config(app, proxy_headers=False, timeout_graceful_shutdown=8))
        app.state.runtime_control = RuntimeControl(Path(bootstrap["directory"]))
        server.run(sockets=[listener])
        return 0 if server.started else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bootstrap-fd", type=int, required=True)
    args = parser.parse_args()
    with os.fdopen(args.bootstrap_fd) as stream:
        bootstrap = json.load(stream)
    raise SystemExit(run_worker(bootstrap))
