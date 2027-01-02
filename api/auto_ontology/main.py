"""ASGI entry point of Auto Ontology, the search service only the MetaTables API calls (ADR 0038)."""

from .service import create_app

app = create_app()
