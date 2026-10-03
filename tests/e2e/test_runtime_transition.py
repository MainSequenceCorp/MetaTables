"""Real worker restarts across SQLite/PostgreSQL; only SDK identity is stubbed."""

import json
import os
import socket
import subprocess
import threading
import time
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.engine import make_url

from metatables.api.app.development import DevelopmentSupervisor

IDENTITY = """
import os, runpy
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID
from mainsequence import code_repository_context as sdk
from metatables.api.app import runtime
source=sdk.GitCodeRepositorySourceContext(Path.cwd(), 'example.test/development', 'test', 'refs/heads/test', 'a'*40)
sdk.get_git_source_context=lambda **kw: source
sdk.validate_git_source_context=lambda: source
sdk.get_code_repository_context=lambda **kw: SimpleNamespace(organization_environment_uid=None)
from mainsequence.client.models_user import User
from mainsequence.client import Secret
from pydantic import SecretStr
Secret.get_by_uid=classmethod(lambda cls, uid, **kwargs: SimpleNamespace(value=SecretStr('test-transition-caller-seed')))
# Hosted mode reads the API deployment's declared database and its URI Secret.
Secret.get=classmethod(lambda cls, name=None, **kwargs: SimpleNamespace(uid=os.environ['FIXTURE_SECRET_UID'],
    value=SecretStr(os.environ['FIXTURE_RUNTIME_DATABASE_URI'])))
from metatables.api.app import runtime_database
runtime_database.DEPLOYMENT_CONFIGURATION=Path(os.environ['FIXTURE_DEPLOYMENT_CONFIGURATION'])
# The disposable server's login stands in for the shared runtime login.
from sqlalchemy.engine import make_url
runtime_database.RUNTIME_LOGIN=make_url(os.environ['FIXTURE_RUNTIME_DATABASE_URI']).username
User.get_authenticated_user_details=classmethod(lambda cls: SimpleNamespace(
    uid=os.environ['FIXTURE_USER_UID'], is_active=True, is_organization_admin=True, active_team_uids=[]))
runpy.run_module('metatables.api.app.development', run_name='__main__')
"""


@pytest.fixture
def transition_catalog():
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url
    value = os.environ.get("METATABLES_TEST_CATALOG_URL")
    if not value:
        pytest.skip("Run with scripts/test_postgresql.py for a disposable PostgreSQL catalog")
    url = make_url(value)
    assert url.host in {'localhost','127.0.0.1'} and url.database == 'metatables_test_catalog'
    root = create_engine(url.set(drivername='postgresql+psycopg2'), isolation_level='AUTOCOMMIT')
    name = 'metatables_transition_' + uuid4().hex
    with root.connect() as connection:
        connection.exec_driver_sql(f'CREATE DATABASE {name}')
    try:
        yield url.set(database=name).render_as_string(hide_password=False)
    finally:
        with root.connect() as connection:
            connection.exec_driver_sql(f'DROP DATABASE {name} WITH (FORCE)')
        root.dispose()


def test_switch_local_hosted_and_back_restarts_worker_and_preserves_stores(tmp_path, monkeypatch, transition_catalog):
    catalog = transition_catalog
    configuration = tmp_path / "configuration.yaml"
    configuration.write_text("local_mode_available: true\nlocal_credentials:\n  provider: file\n  key_directory: .test-credential-keys\n")
    deployed = tmp_path / "deployed.yaml"
    deployed.write_text("local_mode_available: false\nruntime_database:\n  engine: postgresql\n"
                        "  uri_secret: METATABLES_RUNTIME_DATABASE\n  tls:\n    mode: disable\n")
    user, secret_uid = uuid4(), uuid4()
    project = Path(__file__).resolve().parents[2]
    environment = {name: os.environ[name] for name in ("PATH", "HOME", "TMPDIR") if name in os.environ}
    environment.update(METATABLES_LOCAL_STORAGE_DIR=str(tmp_path / "storage"),
        PYTHONPATH=f"{project}:{project / 'src'}", FIXTURE_USER_UID=str(user),
        FIXTURE_SECRET_UID=str(secret_uid), FIXTURE_RUNTIME_DATABASE_URI=catalog,
        FIXTURE_DEPLOYMENT_CONFIGURATION=str(deployed),
        METATABLES_LOCAL_RUNTIME="true")  # Cannot override explicit hosted selection.
    # The deployment gate below runs in this process against the same declaration.
    monkeypatch.setattr("metatables.api.app.configuration.DEPLOYMENT_CONFIGURATION", deployed)
    monkeypatch.setattr("metatables.api.app.runtime_database.read_secret", lambda name: (secret_uid, catalog))
    monkeypatch.setattr("metatables.api.app.runtime_database.RUNTIME_LOGIN", make_url(catalog).username)
    real_popen = subprocess.Popen
    workers = []
    log = (tmp_path / "workers.log").open("wb")
    def spawn(command, **kwargs):
        assert not workers or workers[-1].poll() is not None, "Old worker is still running"
        worker = real_popen([command[0], "-c", IDENTITY, *command[3:]],
                            **kwargs, stdout=log, stderr=log)
        workers.append(worker)
        return worker
    monkeypatch.setattr("metatables.api.app.development.subprocess.Popen", spawn)
    token = "t" * 48
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0)); listener.listen(128)
        supervisor = DevelopmentSupervisor(project_dir=tmp_path, configuration=configuration,
            process_env=environment, listener=listener, token=token, admin_port=19473)
        stop, errors = threading.Event(), []
        def supervise():
            try:
                while not stop.wait(.02):
                    code = supervisor.poll()
                    if code is not None:
                        errors.append(f"Supervisor exited: {code}"); return
            except Exception as exc:
                errors.append(str(exc))
        thread = threading.Thread(target=supervise, daemon=True)
        thread.start()
        with httpx.Client(base_url=f"http://127.0.0.1:{listener.getsockname()[1]}", timeout=1,
                          headers={"X-MetaTables-Local-Token": token}) as client:
            def post_when_idle(path, **kwargs):
                deadline = time.monotonic() + 5
                while True:
                    response = client.post(path, **kwargs)
                    if response.status_code != 409 or response.json().get('detail') != 'Other API requests are active; retry when they finish.':
                        return response
                    if time.monotonic() >= deadline:
                        return response
                    # The preceding response can reach the client just before
                    # the worker finishes releasing its request lease.
                    time.sleep(.05)

            def ready(local, previous=None):
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    assert not errors, errors
                    try:
                        response = client.get("/runtime-context/")
                        if response.status_code == 200:
                            body = response.json()
                            if body["local_mode"] == local and body["runtime_instance_id"] != previous:
                                return body
                    except httpx.TransportError:
                        pass
                    time.sleep(.05)
                pytest.fail("Worker failed to become ready: " + (tmp_path / "workers.log").read_text()[-4000:])
            try:
                local = ready(True)
                assert local["bootstrap"]["status"] == "migration_required"
                response = post_when_idle("/runtime-bootstrap/migrate/", timeout=30)
                assert response.status_code == 200, response.text
                local = client.get("/runtime-context/").json()
                assert local["dialect"] == "sqlite"
                original_pid = workers[-1].pid
                # Hosted uses the deployment's declared database and never
                # migrates it; Settings cannot prepare it from either mode.
                switched = post_when_idle("/runtime-mode/", json={"mode": "hosted"})
                assert switched.status_code == 202, switched.text
                hosted = ready(False, local["runtime_instance_id"])
                from sqlalchemy.engine import make_url
                assert hosted["bootstrap"]["managed_by"] == "deployment"
                assert hosted["bootstrap"]["status"] == "migration_required"
                assert hosted["bootstrap"]["candidate"]["configuration"]["database_name"] == make_url(catalog).database
                assert workers[-1].pid != original_pid
                assert client.get("/data-sources/", headers={"X-MetaTables-Runtime-Instance": local["runtime_instance_id"]}).status_code == 409
                assert post_when_idle("/runtime-bootstrap/migrate/").status_code == 409
                assert post_when_idle("/data-sources/", json={"display_name": "Too early", "class_type": "postgresql",
                    "configuration": {"host": "never-connect.invalid", "database_name": "fixture",
                                      "database_user": "fixture"}}).status_code == 409
                from metatables.api.app.bootstrap import deploy_runtime_database
                assert deploy_runtime_database(user)["status"] == "initialized"
                # A deployment takes effect when the API restarts.
                assert post_when_idle("/runtime-mode/", json={"mode": "local"}).status_code == 202
                local = ready(True, hosted["runtime_instance_id"])
                assert post_when_idle("/runtime-mode/", json={"mode": "hosted"}).status_code == 202
                hosted = ready(False, local["runtime_instance_id"])
                assert hosted["bootstrap"]["active"], hosted["bootstrap"]
                runtime_uid = hosted["data_source"]["uid"]
                created = post_when_idle("/data-sources/", json={"class_type": "postgresql",
                    "display_name": "Transition fixture", "configuration": {
                        "host": "never-connect.invalid", "database_name": "fixture", "database_user": "fixture"}})
                assert created.status_code == 201, created.text
                hosted_uid = created.json()["uid"]
                assert post_when_idle("/runtime-mode/", json={"mode": "local"}).status_code == 202
                back = ready(True, hosted["runtime_instance_id"])
                assert back["data_source"]["uid"] == local["data_source"]["uid"]
                # Each mode lists only its own registrations.
                sources = client.get("/data-sources/").json()["results"]
                assert [row["uid"] for row in sources] == [local["data_source"]["uid"]]
                assert post_when_idle("/runtime-mode/", json={"mode": "hosted"}).status_code == 202
                ready(False, back["runtime_instance_id"])
                assert client.get(f"/data-sources/{hosted_uid}/").status_code == 200
                assert client.get(f"/data-sources/{runtime_uid}/").status_code == 200
                deadline = time.monotonic() + 2
                while json.loads(supervisor.selection.read_text())["mode"] != "hosted" and time.monotonic() < deadline:
                    time.sleep(.02)
                assert json.loads(supervisor.selection.read_text())["mode"] == "hosted"
                assert len(workers) == 6
            finally:
                stop.set(); thread.join(timeout=2)
                supervisor.close()
                log.close()
