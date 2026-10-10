"""The hosted runtime database is declared by the deployment (ADR 0001, MetaTables #13).

configuration.yaml names the engine, the Environment Secret holding the
connection URI and the public settings. API pods, the deployment's migration
Job and the developer launcher's Hosted mode resolve the same declaration, so
no process keeps its own pointer to the database.
"""

from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.engine import make_url

from metatables.api.app.configuration import DEPLOYMENT_CONFIGURATION, DeploymentConfiguration
from metatables.api.backend.integrations.catalog_data_sources import parse_configuration
from metatables.api.backend.integrations.credential_store import CredentialStoreError

# Every Environment's runtime database is opened by this one login. Database
# roles are server-wide, so one `metatables` login per database server serves
# every Environment's database on it; no Environment chooses its own.
RUNTIME_LOGIN = "metatables"
URI_SCHEMES = {"postgresql": {"postgresql", "postgres"}, "timescale_db": {"postgresql", "postgres"},
               "mysql": {"mysql"}, "mssql": {"mssql"}}
URI_EXAMPLES = {"postgresql": f"postgresql://{RUNTIME_LOGIN}:password@host:5432/database",
                "timescale_db": f"postgresql://{RUNTIME_LOGIN}:password@host:5432/database",
                "mysql": f"mysql://{RUNTIME_LOGIN}:password@host:3306/database",
                "mssql": f"mssql://{RUNTIME_LOGIN}:password@host:1433/database"}
DEPLOYMENT_MANAGED = ("The deployment manages the hosted runtime database. Change runtime_database in the API's "
                      "configuration.yaml or its Environment Secret, then deploy the API.")


class RuntimeDatabaseError(RuntimeError):
    """A declaration problem, phrased for the person who can fix it; never a Secret value."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def read_secret(name: str) -> tuple[UUID, str]:
    """Read one Secret of the caller's Environment by name."""
    from mainsequence.client import Secret
    from mainsequence.client.utils import DoesNotExist
    try:
        secret = Secret.get(name=name, timeout=30)
        value = secret.value.get_secret_value() if secret.value is not None else ""
        if not secret.uid or not value:
            raise ValueError("Empty Secret")
        return UUID(str(secret.uid)), value
    except DoesNotExist as exc:
        raise RuntimeDatabaseError("unavailable", f"Cannot read the Environment Secret {name}. Create it in this "
                                   "Environment, then deploy the API.") from exc
    except Exception as exc:
        raise RuntimeDatabaseError("unavailable", f"Cannot read the Environment Secret {name}. Check platform "
                                   "connectivity and the API's access to this Secret.") from exc


def declaration(config):
    # The developer launcher's own configuration.yaml only grants the developer
    # capability; its Hosted mode uses the database the API deployment declares.
    path = DEPLOYMENT_CONFIGURATION if config.developer_mode else config.configuration_path
    return DeploymentConfiguration.load(path).runtime_database


class DeclaredPassword:
    """Serve the runtime login's password from the URI Secret; other references use the base store."""

    def __init__(self, store, uid: UUID, password: str):
        self.store, self.uid, self._password = store, uid, password

    def resolve(self, uid, purpose):
        if uid != self.uid:
            return self.store.resolve(uid, purpose)
        if purpose != "database_password":
            raise CredentialStoreError("credential_purpose_mismatch")
        return self._password

    def create(self, value, purpose):
        return self.store.create(value, purpose)

    def delete(self, uid):
        if uid == self.uid:
            raise CredentialStoreError("credential_in_use")
        self.store.delete(uid)

    def descriptor(self):
        return self.store.descriptor()


def declared_database(config, store):
    """Return (declaration, public candidate, credential store) for this deployment."""
    declared = declaration(config)
    if declared is None:
        raise RuntimeDatabaseError("unconfigured", "This deployment declares no runtime database. Add runtime_database "
                                   "to the API's configuration.yaml, then deploy the API.")
    uri_uid, uri = read_secret(declared.uri_secret)
    try:
        url = make_url(uri)
        valid = (url.get_backend_name() in URI_SCHEMES[declared.engine] and not url.query
                 and all((url.host, url.database, url.username, url.password)))
    except Exception:
        valid = False
    if not valid:
        raise RuntimeDatabaseError("incompatible", f"The Environment Secret {declared.uri_secret} must hold a URI "
                                   f"such as {URI_EXAMPLES[declared.engine]}, with no query options; TLS and the "
                                   "schema are set in configuration.yaml.")
    if url.username != RUNTIME_LOGIN:
        raise RuntimeDatabaseError("incompatible", f"The Environment Secret {declared.uri_secret} must log in as "
                                   f"{RUNTIME_LOGIN}, the login every Environment's runtime database uses.")
    values = dict(host=url.host, database_name=url.database, database_user=url.username,
                  password_secret_uid=str(uri_uid))
    if url.port is not None:
        values["port"] = url.port
    if declared.default_schema:
        values["default_schema"] = declared.default_schema
    tls = declared.tls
    if declared.engine == "mssql":
        values.update(encrypt=tls.mode != "disable", trust_server_certificate=tls.mode == "require")
    else:
        values["ssl_mode"] = tls.mode
        for field, name in (("tls_ca_secret_uid", tls.ca_secret), ("tls_certificate_secret_uid", tls.client_certificate_secret),
                            ("tls_key_secret_uid", tls.client_key_secret)):
            if name:
                values[field] = str(read_secret(name)[0])
    try:
        configuration = parse_configuration(declared.engine, values).model_dump(mode="json")
    except ValidationError as exc:
        problems = "; ".join(error["msg"] for error in exc.errors(include_input=False, include_context=False))
        raise RuntimeDatabaseError("incompatible", f"runtime_database is not a valid {declared.engine} "
                                   f"configuration: {problems}") from None
    candidate = dict(display_name=url.database, class_type=declared.engine, configuration=configuration)
    return declared, candidate, DeclaredPassword(store, uri_uid, url.password)
