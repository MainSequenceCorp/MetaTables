"""Questions, answered with the AI subscription an admin chose (ADR 0038).

Auto Ontology writes SQL by letting an AI model search its catalog and submit a query. It
calls a model with a key of its own, and there is none here. This asks the platform instead,
which holds the subscription: an admin chooses one in the MetaTables Admin and gives this API
the use of it. Its sign-in or key never comes here.

No query runs and no row is read. The model gets the question, and the names, types, keys and
descriptions of tables and columns.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from .database import SCHEMA

logger = logging.getLogger("auto_ontology.platform")

KEY = "metatables_question_model"  # in Auto Ontology's own table of settings
ANSWER_SECONDS = 95.0  # MetaTables waits 100
CHECK_SECONDS = 50.0
# The platform runs a few model calls of an Organization at a time and refuses the next one.
BUSY_SECONDS = 2.0
# Below this, the model is told to submit what it has.
LITTLE_TIME = 30.0
# Three searches, a query and a few corrections: a call takes 5 to 15 seconds.
TOOL_CALLS = 10
NO_MODEL = "This Auto Ontology has no AI model, so it answers searches and no questions."

NO_QUERIES = ("No query can run here and no stored value can be read: there is no run_sql. Call retrieve "
              "for the tables the question needs, then submit. What you submit is checked against the "
              "schema, not run.")
RULES = ("HOW THIS RUNS\nsubmit is free, and a query that does not fit the schema comes back with what to "
         "fix. Name in assumptions what you could not check, such as how a value is stored.")
TIME_IS_UP = "Time is almost up. Submit your best query now."
GUIDE = ("Each of your replies is one tool call: `tool` is its name, and `arguments` its arguments, as a "
         "JSON object written in a string. The result comes in the next message. The tools:")
COMMON_WORDS = frozenset("""about after all and any are between but can does each find for from get give had has
    have how into its list many more most much not our out over per show than that the their them then there
    these they this those was were what when where which who whose why will with you your""".split())


class CannotAnswer(RuntimeError):
    """Said as it is to the person who asked."""


class Choice(BaseModel):
    """A subscription or key saved on the platform, and one of its models."""

    provider: str = Field(min_length=1, max_length=100)
    model: str = Field(min_length=1, max_length=200)
    credential_uid: UUID
    name: str = ""  # the name its owner gave it; the platform says it


class Question(BaseModel):
    question: str = Field(min_length=1, max_length=4000)


def _database():
    import psycopg
    from auto_ontology.infra.postgres import get_postgres_connection_string

    return psycopg.connect(get_postgres_connection_string())


def chosen() -> Choice | None:
    with _database() as connection:
        row = connection.execute(f"SELECT value FROM {SCHEMA}.configurations WHERE key = %s", (KEY,)).fetchone()
    return Choice.model_validate_json(row[0]) if row else None


def choose(choice: Choice | None) -> None:
    with _database() as connection:
        if choice is None:
            connection.execute(f"DELETE FROM {SCHEMA}.configurations WHERE key = %s", (KEY,))
        else:
            connection.execute(
                f"INSERT INTO {SCHEMA}.configurations (key, value) VALUES (%s, %s) ON CONFLICT (key) "
                "DO UPDATE SET value = EXCLUDED.value, updated_at = now()", (KEY, choice.model_dump_json()))


def _why(code: str) -> str:
    """A failure the platform recorded, in words."""
    if code == "provider_credential_unavailable":
        return "the chosen subscription cannot be used any more: sign in to it again, or choose another"
    if code == "provider_http_429":
        return "the chosen subscription reached its usage limit"
    if code in ("provider_http_401", "provider_http_402", "provider_http_403"):
        return f"the AI provider refused the chosen subscription ({code})"
    return f"the AI provider did not answer the request ({code or 'unknown'})"


def complete(choice: Choice, messages: list[dict[str, str]], schema: dict[str, Any], *, until: float,
             conversation: str | None = None):
    """One model call through the platform, which holds the key and records the call."""
    from mainsequence.client import (
        InferenceClient,
        InferenceExecutionError,
        InferenceTransportError,
    )
    from mainsequence.client.exceptions import ApiError, RateLimitError

    key = uuid4().hex
    while True:
        left = until - time.monotonic()
        if left <= 1:
            raise CannotAnswer("the AI model did not answer in time")
        try:
            return InferenceClient().complete(
                provider=choice.provider, model=choice.model, model_provider_credential_uid=choice.credential_uid,
                messages=messages, response_schema=schema, conversation_uid=conversation, idempotency_key=key,
                timeout=left)
        except RateLimitError:
            time.sleep(min(BUSY_SECONDS, left))
        except InferenceExecutionError as exc:
            logger.warning("model call %s failed: %s", exc.result.request_uid, exc.result.error_code)
            if exc.result.error_code in ("structured_output_invalid", "provider_incomplete_output"):
                return exc.result
            raise CannotAnswer(_why(exc.result.error_code)) from exc
        except InferenceTransportError as exc:
            raise CannotAnswer("the AI model did not answer in time") from exc
        except ApiError as exc:
            logger.warning("the platform refused a model call: %s", exc)
            raise CannotAnswer("the platform does not let Auto Ontology use the chosen subscription or "
                               f"model ({type(exc).__name__}): choose it again in the Admin") from exc


def check(choice: Choice) -> Choice:
    """Ask the model for one word, so a choice that cannot work is never saved."""
    answer = complete(choice, [{"role": "user", "content": "Reply with ok set to true."}], {
        "type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"],
        "additionalProperties": False}, until=time.monotonic() + CHECK_SECONDS)
    if answer.status != "completed":
        raise CannotAnswer("the chosen model does not reply in the form asked of it: choose another model")
    return choice.model_copy(update={"name": answer.custom_id or ""})


def _as_text(message: Any) -> dict[str, str]:
    """A message of Auto Ontology's as the platform takes it: text from one of three roles."""
    if message.type == "ai" and message.tool_calls:
        call = message.tool_calls[0]
        return {"role": "assistant", "content": json.dumps(
            {"tool": call["name"], "arguments": json.dumps(call["args"])})}
    role = {"system": "system", "ai": "assistant"}.get(message.type, "user")
    return {"role": role, "content": f"Result:\n{message.content}" if message.type == "tool" else str(message.content)}


@dataclass
class Subscription:
    """The chat model Auto Ontology talks to.

    The platform's model calls take text and a JSON schema for the reply, and no tools. So the
    tools are described in the text, and the schema asks for the name of one and its arguments.
    """

    choice: Choice
    until: float
    tools: list[dict[str, Any]] = field(default_factory=list)
    # Shared by every copy: the platform's conversation, and why the last call failed.
    state: dict[str, str] = field(default_factory=dict)

    def bind_tools(self, tools: list[dict[str, Any]], **_: Any) -> Subscription:
        return Subscription(self.choice, self.until, [tool["function"] for tool in tools], self.state)

    def invoke(self, messages: list[Any], **_: Any):
        from langchain_core.messages import AIMessage

        names = [str(tool["name"]) for tool in self.tools]
        sent = [_as_text(message) for message in messages]
        sent[0]["content"] += "\n\n" + "\n".join([GUIDE, *(json.dumps(
            {part: tool[part] for part in ("name", "description", "parameters")}) for tool in self.tools)])
        if self.until - time.monotonic() < LITTLE_TIME:
            sent.append({"role": "user", "content": TIME_IS_UP})
        try:
            answer = complete(self.choice, sent, {
                "type": "object", "additionalProperties": False, "required": ["tool", "arguments"],
                "properties": {"tool": {"type": "string", "enum": names}, "arguments": {"type": "string"}},
            }, until=self.until, conversation=self.state.get("conversation"))
        except CannotAnswer as exc:
            self.state["failure"] = str(exc)
            raise
        self.state["conversation"] = answer.conversation_uid
        content = (answer.output or {}).get("content")
        try:
            arguments = json.loads(content["arguments"])
            if not isinstance(arguments, dict):
                raise TypeError("arguments must be an object")
        except (KeyError, TypeError, ValueError):  # Auto Ontology asks for a tool call again
            return AIMessage(content="That was not a tool call.")
        return AIMessage(content="", tool_calls=[{"name": content["tool"], "args": arguments, "id": uuid4().hex}])


def words_of(query: str) -> list[str]:
    """What to look for in names: no common words, and no plural endings."""
    words = [word for word in re.findall(r"[a-z0-9]+", query.lower()) if len(word) > 2 and word not in COMMON_WORDS]
    return list(dict.fromkeys(re.sub(r"(ies|s)$", "", word) if len(word) > 4 else word for word in words))


def prepare() -> None:
    """Let Auto Ontology write SQL with no embedding model and no database to run it on."""
    from auto_ontology.retrieval.text_to_sql.react import catalog, prompts

    def by_words(ctx, query, labels):
        """In place of its search by meaning: tables, columns and concepts by how many words match."""
        kinds = set(labels) | {catalog._PHYSICAL_LABELS[label] for label in labels if label in catalog._PHYSICAL_LABELS}
        schemas = catalog.fetch_schema_ids_for_database(ctx.database_name) if ctx.database_name else []
        found: dict[str, dict] = {}
        matches: dict[str, int] = {}
        for word in words_of(query):
            for hit in catalog._names_found([word], kinds, schemas, include_description=True):
                found[hit["id"]] = {"id": hit["id"], "label": hit["label"], "name": hit.get("name")}
                matches[hit["id"]] = matches.get(hit["id"], 0) + 1
        best = sorted(found.values(), key=lambda hit: -matches[hit["id"]])
        more = catalog.expand_info([{"id": hit["id"], "label": hit["label"]} for hit in best]) if best else {}
        return [{**hit, **(more.get(hit["id"]) or more.get(str(hit["id"])) or {})} for hit in best]

    catalog._meaning_hits = by_words
    catalog._uncovered_physical_hits = lambda *_: []
    prompts.interactive_rules = lambda **_: RULES
    prompts.NO_QUERIES_LEFT = NO_QUERIES


def write_sql(question: str, choice: Choice) -> str:
    from auto_ontology.retrieval.text_to_sql.react.context import (
        SubmitOutcome,
        SubmitStatus,
        ToolContext,
    )
    from auto_ontology.retrieval.text_to_sql.react.loop import run_episode
    from mainsequence.client import remaining_request_seconds

    with _database() as connection:
        databases = connection.execute("SELECT name, dialect FROM catalog_database ORDER BY name").fetchall()
    if not databases:
        raise CannotAnswer("it has read no tables yet")
    only = databases[0][0] if len(databases) == 1 else None
    dialect = databases[0][1] or "postgres"
    caller = remaining_request_seconds()
    model = Subscription(choice, time.monotonic() + min(ANSWER_SECONDS, ANSWER_SECONDS if caller is None else caller - 3))
    result = run_episode(model, ToolContext(
        # Names only: nothing can be run on them.
        connectors=[SimpleNamespace(database_name=name, dialect=kind or "postgres") for name, kind in databases],
        database_name=only, database_chosen=only is not None, question=question, max_tool_calls=TOOL_CALLS,
        can_run_queries=lambda: False, submit_sql=lambda _: SubmitOutcome(status=SubmitStatus.PASSED),
    ), question=question, dialect=dialect)
    logger.info("a question ended after %d tool calls: %s", result.tool_calls, result.reason)
    if result.submission is None or not result.submission.sql:
        raise CannotAnswer(model.state.get("failure") or "the AI model found no query for this question")
    return result.submission.sql


app = FastAPI(title="Questions", docs_url=None, redoc_url=None, openapi_url=None)


def serves(path: str) -> bool:
    return path in ("/metatables/model", "/api/chat/completions")


@app.get("/metatables/model")
def get_model() -> dict[str, Choice | None]:
    return {"model": chosen()}


@app.put("/metatables/model")
def put_model(choice: Choice) -> dict[str, Choice]:
    try:
        choice = check(choice)
    except CannotAnswer as exc:
        raise HTTPException(422, str(exc)) from exc
    choose(choice)
    return {"model": choice}


@app.delete("/metatables/model")
def delete_model() -> dict[str, None]:
    choose(None)
    return {"model": None}


@app.post("/api/chat/completions")
def answer(body: Question) -> StreamingResponse:
    """In the form of Auto Ontology's own route, which MetaTables reads from one elsewhere too."""
    choice = chosen()
    if choice is None:
        raise HTTPException(501, NO_MODEL)
    try:
        event = {"type": "result", "answer": {"sql_code": write_sql(body.question, choice)}}
    except CannotAnswer as exc:
        event = {"type": "error", "reason": str(exc)}
    except Exception:
        logger.exception("a question failed")
        event = {"type": "error"}
    return StreamingResponse(iter([f"data: {json.dumps(event)}\n\n", "data: [DONE]\n\n"]),
                             media_type="text/event-stream")
