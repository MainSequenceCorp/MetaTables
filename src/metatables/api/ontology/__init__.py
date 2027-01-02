"""Auto Ontology beside a deployment of the API (ADR 0038, ADR 0041).

Everything MetaTables knows about Auto Ontology is in this package. The routes always
exist; in a deployment that runs no Auto Ontology they answer ``ontology_not_deployed``.
"""

from __future__ import annotations

from collections.abc import Callable

from fastapi import FastAPI


def register(service: FastAPI) -> None:
    """Add the /ontology/ routes and, when Auto Ontology is deployed, its client."""
    from metatables.api.ontology.client import OntologyClient
    from metatables.api.ontology.routes import router
    from metatables.api.ontology.settings import OntologySettings

    settings = OntologySettings.from_environment()
    service.state.ontology_client = OntologyClient(settings) if settings else None
    service.include_router(router)


def start(service: FastAPI, sessions: Callable) -> Callable[[], None]:
    """Start sending authored descriptions and concepts; returns what stops it."""
    client = getattr(service.state, "ontology_client", None)
    if client is None:
        return lambda: None
    from metatables.api.ontology.connector import OntologyConnector

    connector = OntologyConnector(client, sessions)
    connector.start()

    def stop() -> None:
        connector.stop()
        client.close()

    return stop


def what_to_read(sessions: Callable) -> tuple[list[str], dict[tuple[str, str], list[tuple[str, str, bool]]]]:
    """The database schemas of MetaTables' tables, and the tables it sends with concepts,
    which needs no grant: each one's columns with their types and whether they can be null."""
    from metatables.api.ontology.connector import physical_schemas, sent_tables

    with sessions() as session:
        return physical_schemas(session), sent_tables(session)


def send_everything(sessions: Callable) -> dict[str, int]:
    """Send every authored description and concept now, for the daily Job. Changes only what
    differs, so what the connector could not send is sent here."""
    from metatables.api.ontology.client import OntologyClient
    from metatables.api.ontology.connector import send_all
    from metatables.api.ontology.settings import OntologySettings

    client = OntologyClient(OntologySettings.from_environment())
    try:
        with sessions() as session:
            return send_all(client, session)
    finally:
        client.close()
