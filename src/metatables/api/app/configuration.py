"""Deployment capabilities are code-owned configuration, never environment switches."""

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator

# The deployed API's own file. Every hosted process reads its runtime database here.
DEPLOYMENT_CONFIGURATION = Path(__file__).resolve().parents[1] / "metatables" / "configuration.yaml"


class LocalCredentialConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    provider: Literal["native", "file"] = "native"
    key_directory: Path | None = None


class RuntimeDatabaseTLS(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    mode: Literal["disable", "require", "verify-ca", "verify-full"] = "require"
    ca_secret: str | None = Field(default=None, min_length=1)
    client_certificate_secret: str | None = Field(default=None, min_length=1)
    client_key_secret: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def paired_client_certificate(self):
        if bool(self.client_certificate_secret) != bool(self.client_key_secret):
            raise ValueError("client_certificate_secret and client_key_secret must be set together.")
        return self


class RuntimeDatabaseConfiguration(BaseModel):
    """The hosted runtime database (MetaTables #13): Secret names and public settings only.

    Host, port, database, login and password come only from the URI in the
    Environment Secret named by uri_secret; certificates only from the named Secrets.
    """
    model_config = ConfigDict(extra="forbid", frozen=True)
    engine: Literal["postgresql", "timescale_db", "mysql", "mssql"]
    uri_secret: str = Field(min_length=1)
    default_schema: str | None = Field(default=None, min_length=1)
    tls: RuntimeDatabaseTLS = Field(default_factory=RuntimeDatabaseTLS)

    @model_validator(mode="after")
    def engine_supports_tls_files(self):
        if self.engine == "mssql" and (self.tls.ca_secret or self.tls.client_certificate_secret):
            raise ValueError("SQL Server uses its configured driver certificate validation; remove the TLS Secrets.")
        return self


class ServingConfiguration(BaseModel):
    """How much one API process runs at once (ADR 0022).

    ``concurrency`` is T: route handler threads, data requests admitted at once,
    catalog connections, and login-role connections per database server. Maximum
    pods × 3T must stay within the database's ``max_connections``, minus a reserve
    for other clients.
    """
    model_config = ConfigDict(extra="forbid", frozen=True)
    concurrency: StrictInt = Field(default=20, ge=1)


class DeploymentConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    local_mode_available: StrictBool = False
    local_credentials: LocalCredentialConfiguration = Field(default_factory=LocalCredentialConfiguration)
    runtime_database: RuntimeDatabaseConfiguration | None = None
    serving: ServingConfiguration = Field(default_factory=ServingConfiguration)

    @classmethod
    def load(cls, path: Path | None = None):
        selected = path or Path.cwd() / "configuration.yaml"
        if not selected.exists():
            if path is not None:
                raise RuntimeError(f"Configuration file does not exist: {selected}")
            return cls()
        try:
            values = yaml.safe_load(selected.read_text(encoding="utf-8"))
            return cls.model_validate(values)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            raise RuntimeError(f"Invalid deployment configuration: {selected}") from exc

    def require_development(self):
        if not self.local_mode_available:
            raise RuntimeError("Local development is disabled by configuration.yaml.")
