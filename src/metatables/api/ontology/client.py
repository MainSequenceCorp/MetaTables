"""HTTP calls to Auto Ontology's public API. Its routes and field names appear only here."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import httpx

from metatables.api.ontology.settings import OntologySettings

TIMEOUT_SECONDS = 30.0
# Under the 120 s bound of one in-process API call from an MCP tool.
QUESTION_TIMEOUT_SECONDS = 100.0
TABLE_KINDS = ("Table", "View")


class OntologyUnavailable(RuntimeError):
    """Auto Ontology did not answer, or refused the request."""


@dataclass(frozen=True)
class Hit:
    """One search result, named the way the catalog names things."""

    node_id: str
    kind: str  # "table", "column" or "term"
    name: str
    schema: str = ""
    table: str = ""  # the table of a column hit
    table_node_id: str = ""
    synonyms: tuple[str, ...] = ()


@dataclass(frozen=True)
class Term:
    term_id: str
    name: str
    synonyms: tuple[str, ...] = ()
    tables: tuple[str, ...] = field(default_factory=tuple)  # table names


def _crumb(crumbs: list[dict[str, Any]], kind: str) -> dict[str, Any]:
    return next((c for c in crumbs if str(c.get("type", "")).lower() == kind), {})


class OntologyClient:
    def __init__(self, settings: OntologySettings, *, transport: httpx.BaseTransport | None = None):
        self._http = httpx.Client(
            base_url=settings.url,
            headers={"x-api-key": settings.token} if settings.token else {},
            timeout=TIMEOUT_SECONDS,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def _request(self, method: str, path: str, **kwargs) -> Any:
        try:
            response = self._http.request(method, path, **kwargs)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise OntologyUnavailable(f"{method} {path}: {type(exc).__name__}") from exc

    def search(self, text: str, *, kinds: tuple[str, ...] = ()) -> list[Hit]:
        """Substring search over tables, columns, terms and their synonyms."""
        filters: dict[str, Any] = {"description": True, "synonyms": True}
        if kinds:
            filters["objects"] = list(kinds)
        body = self._request("POST", "/api/search/global-search",
                             json={"search_term": text, "filters": filters})
        hits = []
        for item in body.get("data") or []:
            kind, crumbs = str(item.get("type", "")), item.get("breadcrumbs") or []
            common = dict(node_id=str(item.get("id", "")), name=str(item.get("name") or ""),
                          schema=str(_crumb(crumbs, "schema").get("name") or ""))
            if kind in TABLE_KINDS:
                hits.append(Hit(kind="table", **common))
            elif kind == "Column":
                table = _crumb(crumbs, "table") or _crumb(crumbs, "view")
                hits.append(Hit(kind="column", table=str(table.get("name") or ""),
                                table_node_id=str(table.get("id") or ""), **common))
            elif kind == "Term":
                hits.append(Hit(kind="term", synonyms=tuple(item.get("synonyms") or ()), **common))
        return hits

    def terms(self, text: str, *, limit: int) -> list[Term]:
        body = self._request("GET", "/api/terms", params={"query": text, "limit": limit})
        return [self.term(str(item["id"])) for item in body.get("terms") or []]

    def term(self, term_id: str) -> Term:
        data = self._request("GET", f"/api/terms/{term_id}").get("data") or {}
        return Term(
            term_id=term_id, name=str(data.get("name") or ""),
            synonyms=tuple(data.get("synonyms") or ()),
            tables=tuple(str(t.get("name") or "") for t in data.get("tables") or [] if t.get("name")),
        )

    def describe(self, node_id: str, description: str) -> None:
        """Set an authored description, certified so it is not generated over."""
        self._request("PATCH", f"/api/nodes/{node_id}",
                      json={"description": description, "description_certified": True})

    def ask(self, question: str) -> str:
        """The SQL Auto Ontology writes for a question; its rows and prose are not read."""
        try:
            with self._http.stream("POST", "/api/chat/completions", json={"question": question},
                                   headers={"Accept": "text/event-stream"},
                                   timeout=QUESTION_TIMEOUT_SECONDS) as response:
                response.raise_for_status()
                for line in response.iter_lines():
                    if not line.startswith("data:"):
                        continue
                    payload = line.removeprefix("data:").strip()
                    if payload == "[DONE]":
                        break
                    try:
                        event = json.loads(payload)
                    except ValueError:
                        continue
                    if event.get("type") == "error":
                        raise OntologyUnavailable("the question could not be answered")
                    if event.get("type") == "result":
                        return str((event.get("answer") or {}).get("sql_code") or "")
        except httpx.HTTPError as exc:
            raise OntologyUnavailable(f"POST /api/chat/completions: {type(exc).__name__}") from exc
        return ""
