"""Deployment capabilities are code-owned configuration, never environment switches."""

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr


class LocalCredentialConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    provider: Literal["native", "file"] = "native"
    key_directory: Path | None = None


class DeploymentConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    local_mode_available: StrictBool = False
    application_migration_providers: dict[StrictStr, StrictStr] = Field(default_factory=dict)
    local_credentials: LocalCredentialConfiguration = Field(default_factory=LocalCredentialConfiguration)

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
