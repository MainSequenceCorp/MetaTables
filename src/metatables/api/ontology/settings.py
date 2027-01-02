"""Where Auto Ontology is, for a deployment of the API that runs it (ADR 0038)."""

from __future__ import annotations

import os
from dataclasses import dataclass

RELEASE_ENVIRONMENT = "METATABLES_ONTOLOGY_RELEASE"
URL_ENVIRONMENT = "METATABLES_ONTOLOGY_URL"
TOKEN_ENVIRONMENT = "METATABLES_ONTOLOGY_TOKEN"


@dataclass(frozen=True)
class OntologySettings:
    """``release`` names a FastAPI release of this API's own branch, which the platform gives
    an address and a credential for. ``url`` and ``token`` are for an Auto Ontology elsewhere."""

    url: str = ""
    token: str = ""
    release: str = ""

    @classmethod
    def from_environment(cls) -> "OntologySettings | None":
        """The deployment's Auto Ontology, or None when it runs none."""
        release = (os.environ.get(RELEASE_ENVIRONMENT) or "").strip()
        url = (os.environ.get(URL_ENVIRONMENT) or "").strip().rstrip("/")
        if release and url:
            raise RuntimeError(f"Set {RELEASE_ENVIRONMENT} or {URL_ENVIRONMENT}, not both.")
        if release:
            return cls(release=release)
        if url:
            return cls(url=url, token=(os.environ.get(TOKEN_ENVIRONMENT) or "").strip())
        return None
