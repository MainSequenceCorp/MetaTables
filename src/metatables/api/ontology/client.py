"""HTTP calls to Auto Ontology's public API. Its routes and field names appear only here."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx

from metatables.api.ontology.settings import OntologySettings

TIMEOUT_SECONDS = 30.0
# Auto Ontology answers a write only after its embedding model did (ADR 0041).
WRITE_TIMEOUT_SECONDS = 300.0
# Under the 120 s bound of one in-process API call from an MCP tool.
QUESTION_TIMEOUT_SECONDS = 100.0
# Choosing an AI subscription asks its model for one word.
CHECK_TIMEOUT_SECONDS = 60.0
TABLE_KINDS = ("Table", "View")
# What the platform can answer for a release that is not serving.
NOT_SERVED = frozenset({502, 503, 504})
# When the platform gives no hint how long to wait.
STARTING_RETRY_SECONDS = 5
ZONE_COLOR = "#64748b"


class OntologyUnavailable(RuntimeError):
    """Auto Ontology did not answer, or refused the request."""


class OntologyStarting(OntologyUnavailable):
    """Auto Ontology is starting and was not ready in the time there was. Ask again shortly."""

    def __init__(self, message: str, *, retry_after: int = STARTING_RETRY_SECONDS):
        super().__init__(message)
        self.retry_after = retry_after


class OntologyRefused(OntologyUnavailable):
    """Auto Ontology answered that it does not accept the request; asking again changes nothing."""

    def __init__(self, message: str, *, status: int, detail: Any = None):
        super().__init__(message)
        self.status, self.detail = status, detail


class ConceptsRefused(OntologyRefused):
    """The import was refused, as a whole, because of these concepts."""

    def __init__(self, message: str, *, names: frozenset[str], **kwargs):
        super().__init__(message, **kwargs)
        self.names = names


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


@dataclass(frozen=True)
class CatalogTable:
    """A table Auto Ontology has, with how many concepts it is in."""

    node_id: str
    name: str
    description: str = ""
    concepts: int | None = None


@dataclass(frozen=True)
class CatalogColumn:
    node_id: str
    name: str
    description: str = ""


@dataclass(frozen=True)
class Concept:
    """A concept as Auto Ontology has it now."""

    concept_id: str
    name: str
    description: str = ""
    tables: frozenset[str] = frozenset()  # table node ids
    tags: dict[str, str] = field(default_factory=dict)  # name -> id


@dataclass(frozen=True)
class Attribute:
    attribute_id: str
    name: str
    description: str
    column_id: str


@dataclass(frozen=True)
class Example:
    example_id: str
    name: str
    description: str
    sql: str


@dataclass
class ModelColumn:
    """A column to import. One without a type only points at a column Auto Ontology has."""

    node_id: str
    name: str
    description: str = ""
    type: str = ""
    nullable: bool = True
    unique: bool = False


@dataclass
class ModelTable:
    node_id: str
    schema: str
    name: str
    description: str = ""
    primary_key: list[str] = field(default_factory=list)
    columns: list[ModelColumn] = field(default_factory=list)


@dataclass
class ModelConcept:
    """A concept to import, with the imported tables that are in it: it loses the others."""

    concept_id: str
    name: str
    description: str
    tables: list[str]
    attributes: list[Attribute] = field(default_factory=list)


@dataclass
class Model:
    """What one import sends, for one database."""

    database_id: str
    database: str
    schemas: dict[str, str]  # name -> id
    tables: list[ModelTable] = field(default_factory=list)
    foreign_keys: list[tuple[str, str, str]] = field(default_factory=list)  # column, target column, name
    concepts: list[ModelConcept] = field(default_factory=list)
    links: list[tuple[str, str]] = field(default_factory=list)  # column, attribute of the other concept


def _document(model: Model) -> dict[str, Any]:
    """The model in Auto Ontology's own format."""
    def table(item: ModelTable) -> dict[str, Any]:
        return {"id": item.node_id, "name": item.name, "description": item.description,
                "pk": item.primary_key, "type": "BASE TABLE", "columns": [
                    {"id": column.node_id, "name": column.name, "description": column.description,
                     "type": column.type, "is_nullable": column.nullable, "is_unique": column.unique}
                    for column in item.columns]}

    return {
        "data_layer": {
            "databases": [{"id": model.database_id, "dialect": "postgresql", "schemas": [
                {"id": node_id, "name": name, "database_name": model.database,
                 "tables": [table(item) for item in model.tables if item.schema == name]}
                for name, node_id in model.schemas.items()]}],
            "foreign_keys": [
                {"source_column_id": source, "target_column_id": target, "constraint_name": name}
                for source, target, name in model.foreign_keys],
            "joins": [],
        },
        "semantic_layer": {
            "terms": [
                {"id": item.concept_id, "name": item.name, "description": item.description,
                 "represents": item.tables, "columns_attributes": [
                     {"id": attribute.attribute_id, "name": attribute.name,
                      "description": attribute.description, "column_id": attribute.column_id}
                     for attribute in item.attributes]}
                for item in model.concepts],
            "semantic_fks": [{"column_id": column, "column_attribute_id": attribute, "method": "declared"}
                             for column, attribute in model.links],
        },
    }


def _crumb(crumbs: list[dict[str, Any]], kind: str) -> dict[str, Any]:
    return next((c for c in crumbs if str(c.get("type", "")).lower() == kind), {})


def find_release(name: str) -> Any:
    """The FastAPI release of that name on this API's own branch."""
    from mainsequence.client import ResourceRelease
    from mainsequence.code_repository_context import get_code_repository_context

    branch = get_code_repository_context().code_repository_branch_uid
    found = [release for release in ResourceRelease.filter(name=name, release_kind="fastapi", timeout=30)
             if branch and release.name == name and release.code_repository_branch_uid == branch]
    if len(found) != 1:
        raise OntologyUnavailable(f"this branch has {len(found)} releases named {name}")
    return found[0]


class OntologyClient:
    def __init__(self, settings: OntologySettings, *, transport: httpx.BaseTransport | None = None,
                 find: Callable[[str], Any] = find_release):
        self._http = httpx.Client(
            base_url=settings.url,
            headers={"x-api-key": settings.token} if settings.token else {},
            timeout=TIMEOUT_SECONDS,
            transport=transport,
        )
        self._release_name, self._find, self._release = settings.release, find, None

    def close(self) -> None:
        self._http.close()

    @contextmanager
    def _send(self, method: str, path: str, *, timeout: float = TIMEOUT_SECONDS,
              resend: bool = True, **kwargs) -> Iterator[httpx.Response]:
        """One request, its body not read yet. ``resend`` says that sending it twice does no harm."""
        if self._release_name:
            with self._send_to_release(method, path, timeout, resend, kwargs) as response:
                yield response
        else:
            with self._http.stream(method, path, timeout=timeout, **kwargs) as response:
                yield response

    @contextmanager
    def _send_to_release(self, method: str, path: str, timeout: float, resend: bool,
                         kwargs: dict[str, Any]) -> Iterator[httpx.Response]:
        """Send through the SDK, which starts a sleeping release and waits until it is ready.

        ``timeout`` begins only then. The wait ends with the deadline of the request this API
        is answering, or at the SDK's own limit. The SDK also recognizes a release that fell
        asleep since the last call, and sends again when ``resend`` allows it.
        """
        from mainsequence.client import (
            ReleaseColdStartTimeoutError,
            ReleaseDeadlineTooShortError,
            ReleaseNotDeployedError,
            ReleaseReadinessTimeoutError,
        )
        from mainsequence.client.exceptions import ApiError

        if "content" in kwargs:  # the SDK sends with requests, which names it data
            kwargs["data"] = kwargs.pop("content")
        try:
            if self._release is None:
                self._release = self._find(self._release_name)
            for again in (resend, False):
                answer = self._release.request(method, path, timeout=timeout, idempotent=resend,
                                               stream=True, **kwargs)
                if not (again and answer.status_code in NOT_SERVED):
                    break
                answer.close()  # the SDK asks the platform before the next send, and waits
            try:
                yield httpx.Response(
                    answer.status_code, content=answer.iter_content(chunk_size=None),
                    headers={"content-type": answer.headers.get("content-type", "")},
                    request=httpx.Request(method, f"https://{self._release_name}{path}"))
            finally:
                answer.close()
        except (ReleaseReadinessTimeoutError, ReleaseDeadlineTooShortError,
                ReleaseColdStartTimeoutError) as exc:
            if isinstance(exc, ReleaseDeadlineTooShortError) and exc.runtime_state is None:
                raise OntologyUnavailable(f"{method} {path}: no time was left") from exc
            raise OntologyStarting("it is starting", retry_after=max(
                STARTING_RETRY_SECONDS, math.ceil((exc.retry_after_ms or 0) / 1000))) from exc
        except ReleaseNotDeployedError as exc:
            self._release = None
            raise OntologyUnavailable("it has not been deployed yet") from exc
        except (ApiError, OSError) as exc:  # OSError: the connection broke
            self._release = None  # look again next time: a new deployment can replace it
            raise OntologyUnavailable(f"{method} {path}: {type(exc).__name__}") from exc

    def _request(self, method: str, path: str, **kwargs) -> Any:
        try:
            with self._send(method, path, **kwargs) as response:
                response.read()
            if 400 <= response.status_code < 500 and response.status_code not in (408, 425, 429):
                try:
                    detail = response.json().get("detail")
                except (ValueError, AttributeError):
                    detail = None
                raise OntologyRefused(f"{method} {path}: {response.status_code}",
                                      status=response.status_code, detail=detail)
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
            with self._send("POST", "/api/chat/completions", json={"question": question},
                            headers={"Accept": "text/event-stream"},
                            timeout=QUESTION_TIMEOUT_SECONDS) as response:
                if response.status_code == 501:
                    raise OntologyUnavailable("it has no AI model, which questions need; search for words instead")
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
                        # The reason is this deployment's own; Auto Ontology's message can repeat anything.
                        raise OntologyUnavailable(event.get("reason") or "the question could not be answered")
                    if event.get("type") == "result":
                        return str((event.get("answer") or {}).get("sql_code") or "")
        except httpx.HTTPError as exc:
            raise OntologyUnavailable(f"POST /api/chat/completions: {type(exc).__name__}") from exc
        return ""

    # The AI subscription questions use (api/auto_ontology/questions.py). An Auto Ontology
    # elsewhere has a model of its own.

    @property
    def takes_a_subscription(self) -> bool:
        return bool(self._release_name)

    def workload_user_uid(self) -> str | None:
        """The platform User Auto Ontology runs as, who needs the use of the subscription."""
        from mainsequence.client.exceptions import ApiError

        try:
            if self._release is None:
                self._release = self._find(self._release_name)
        except (ApiError, OSError) as exc:
            raise OntologyUnavailable(f"finding its release: {type(exc).__name__}") from exc
        return self._release.workload_user_uid

    def subscription(self) -> dict[str, Any] | None:
        return self._request("GET", "/metatables/model")["model"]

    def choose_subscription(self, provider: str, model: str, credential_uid: str) -> dict[str, Any]:
        """Auto Ontology tries the model first and refuses a choice that does not work."""
        return self._request("PUT", "/metatables/model", timeout=CHECK_TIMEOUT_SECONDS, json={
            "provider": provider, "model": model, "credential_uid": credential_uid})["model"]

    def forget_subscription(self) -> None:
        self._request("DELETE", "/metatables/model")

    # What the connector reads and writes for concepts named in code (ADR 0041).

    def _write(self, method: str, path: str, **kwargs) -> Any:
        return self._request(method, path, timeout=WRITE_TIMEOUT_SECONDS, resend=method != "POST", **kwargs)

    def databases(self) -> dict[str, str]:
        """Name -> id of the databases Auto Ontology has."""
        body = self._request("GET", "/api/datasources/dbs")
        return {str(item.get("name") or ""): str(item["id"]) for item in body.get("data") or []}

    def schemas(self, database_id: str) -> dict[str, str]:
        body = self._request("GET", f"/api/schemas/{database_id}") or {}
        return {str(item.get("schema_name") or ""): str(item["id"]) for item in body.get("schemas") or []}

    def tables(self, schema_id: str) -> list[CatalogTable]:
        body = self._request("GET", f"/api/tables/{schema_id}")
        return [CatalogTable(node_id=str(item["id"]), name=str(item.get("name") or ""),
                             description=str(item.get("description") or ""), concepts=item.get("terms_count"))
                for item in body.get("data") or []]

    def columns(self, table_id: str) -> dict[str, CatalogColumn]:
        data = self._request("GET", f"/api/columns/{table_id}").get("data") or {}
        return {str(item["column_name"]): CatalogColumn(
                    node_id=str(item["id"]), name=str(item["column_name"]),
                    description=str(item.get("description") or ""))
                for item in data.get("columns") or []}

    def concept_names(self) -> dict[str, str]:
        """Id -> name of every concept that has a table."""
        return {str(item["id"]): str(item.get("name") or "")
                for item in self._request("GET", "/api/terms").get("terms") or []}

    def concept(self, concept_id: str) -> Concept | None:
        try:
            data = self._request("GET", f"/api/terms/{concept_id}").get("data") or {}
        except OntologyRefused as exc:
            if exc.status == 404:
                return None
            raise
        return Concept(
            concept_id=concept_id, name=str(data.get("name") or ""),
            description=str(data.get("description") or ""),
            tables=frozenset(str(table["id"]) for table in data.get("tables") or []),
            tags={str(tag["name"]): str(tag["id"]) for tag in data.get("tags") or []})

    def attributes(self, concept_id: str) -> list[Attribute]:
        body = self._request("GET", f"/api/terms/{concept_id}/column-attributes")
        return [Attribute(attribute_id=str(item["id"]), name=str(item.get("name") or ""),
                          description=str(item.get("description") or ""),
                          column_id=str((item.get("primary_column") or {}).get("id") or ""))
                for item in body.get("data") or []]

    def import_model(self, model: Model) -> None:
        """Create what is missing. What exists is never deleted: the route's default,
        ``replace=true``, would delete every concept and metric the model does not have."""
        try:
            self._write("POST", "/api/model/import", params={"replace": "false", "embed": "true"},
                        content=json.dumps(_document(model)).encode(),
                        headers={"content-type": "application/x-yaml"})
        except OntologyRefused as exc:
            conflicts = (exc.detail or {}).get("conflicts") if isinstance(exc.detail, dict) else None
            names = {conflict["path"][0] if conflict.get("entity_type") in ("term", "column_attribute")
                     and conflict.get("path") else None for conflict in conflicts or [{}]}
            if None in names:  # the catalog, not a concept: it changed since it was read
                raise
            raise ConceptsRefused(str(exc), names=frozenset(names), status=exc.status,
                                  detail=exc.detail) from exc

    def update_concept(self, concept_id: str, changes: dict[str, str]) -> None:
        self._write("PATCH", f"/api/terms/{concept_id}", json=changes)

    def update_attribute(self, concept_id: str, attribute_id: str, changes: dict[str, str]) -> None:
        self._write("PATCH", f"/api/terms/{concept_id}/column-attributes/{attribute_id}", json=changes)

    def tags(self) -> dict[str, str]:
        return {str(item["name"]): str(item["id"])
                for item in self._request("GET", "/api/tags").get("data") or []}

    def create_tag(self, name: str) -> str:
        return str(self._write("POST", "/api/tags", json={"name": name})["data"]["id"])

    def add_tag(self, tag_id: str, concept_id: str) -> None:
        self._write("POST", f"/api/tags/{tag_id}/targets", json={"type": "term", "id": concept_id})

    def remove_tag(self, tag_id: str, concept_id: str) -> None:
        self._write("DELETE", f"/api/tags/{tag_id}/targets/term/{concept_id}")

    def zones(self) -> list[tuple[str, str]]:
        """Id and name of every zone. The route needs a user id and does not use it."""
        body = self._request("GET", "/api/zones", params={"uid": "metatables"})
        return [(str(item["id"]), str(item.get("name") or "")) for item in body.get("data") or []]

    def zone_items(self, zone_id: str) -> list[str]:
        body = self._request("GET", f"/api/zones/{zone_id}", params={"uid": "metatables"})
        return [str(item["id"] if isinstance(item, dict) else item)
                for item in (body.get("data") or {}).get("items") or []]

    def create_zone(self, name: str, items: list[str]) -> str:
        return str(self._write("POST", "/api/zones", json={
            "name": name, "color": ZONE_COLOR, "items": items, "owner_id": None})["data"]["id"])

    def set_zone_items(self, zone_id: str, items: list[str]) -> None:
        self._write("PATCH", f"/api/zones/{zone_id}", json={"items": items})

    def examples(self) -> list[Example] | None:
        """Every example query, or None when this Auto Ontology has them switched off."""
        try:
            body = self._request("GET", "/api/custom-analyses")
        except OntologyRefused as exc:
            if exc.status == 404:
                return None
            raise
        return [Example(example_id=str(item["id"]), name=str(item.get("name") or ""),
                        description=str(item.get("description") or ""), sql=str(item.get("sql") or ""))
                for item in body.get("data") or []]

    def create_example(self, *, name: str, description: str, sql: str) -> str:
        return str(self._write("POST", "/api/custom-analyses", json={
            "name": name, "description": description, "sql": sql})["data"]["id"])

    def replace_example(self, example_id: str, *, name: str, description: str, sql: str) -> None:
        self._write("PUT", f"/api/custom-analyses/{example_id}", json={
            "name": name, "description": description, "sql": sql})

    def delete_example(self, example_id: str) -> None:
        self._write("DELETE", f"/api/custom-analyses/{example_id}")
