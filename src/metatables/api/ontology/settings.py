"""Where Auto Ontology is, for a deployment of the API that runs it (ADR 0038)."""

from __future__ import annotations

import os
from dataclasses import dataclass

URL_ENVIRONMENT = "METATABLES_ONTOLOGY_URL"
TOKEN_ENVIRONMENT = "METATABLES_ONTOLOGY_TOKEN"


@dataclass(frozen=True)
class OntologySettings:
    url: str
    token: str

    @classmethod
    def from_environment(cls) -> "OntologySettings | None":
        """The deployment's Auto Ontology, or None when it runs none."""
        url = (os.environ.get(URL_ENVIRONMENT) or "").strip().rstrip("/")
        if not url:
            return None
        return cls(url=url, token=(os.environ.get(TOKEN_ENVIRONMENT) or "").strip())
