"""MetaTables command line interface.

The table commands call this package's client models. The SDK supplies only
authentication and CodeRepository context; TS requests never target Django.
"""

from __future__ import annotations

import json
import os
import socket
from contextlib import contextmanager
from functools import wraps
from importlib import import_module
from pathlib import Path
from typing import Any
from uuid import UUID

import typer


class _ModelProxy:
    """Resolve the extracted models only when a command needs them."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __getattr__(self, attribute: str) -> Any:
        return getattr(getattr(import_module("metatables.models"), self.name), attribute)


MetaTable = _ModelProxy("MetaTable")
TimeIndexMetaTable = _ModelProxy("TimeIndexMetaTable")
TimeIndexTableUpdate = _ModelProxy("TimeIndexTableUpdate")

from .filters import build_cli_model_filter_rows, parse_cli_model_filters
from .migrations import migrations

app = typer.Typer(help="MetaTables service and client commands", no_args_is_help=True)
meta_table = typer.Typer(help="MetaTable commands")
time_index_table = typer.Typer(help="Time-index table commands")
code_repository = typer.Typer(help="CodeRepository-scoped MetaTables commands")
updates = typer.Typer(help="Time-index table updates")
app.add_typer(meta_table, name="meta-table")
app.add_typer(meta_table, name="meta_table", hidden=True)
app.add_typer(time_index_table, name="time-index-table")
app.add_typer(code_repository, name="code-repository")
code_repository.add_typer(updates, name="time-index-table-updates")
app.add_typer(migrations, name="migrations")

_json_output = False


@app.callback()
def main(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    global _json_output
    _json_output = json_output
    ctx.obj = {"json_output": json_output}


@app.command("serve")
def serve(
    local: bool = typer.Option(False, "--local", help="Run the standalone local runtime."),
    port: int = typer.Option(8001, "--port", min=1, max=65535),
    migrate: bool = typer.Option(False, "--migrate", help="Upgrade the catalog schema before starting."),
) -> None:
    """Run the MetaTables API for local Python library clients."""
    if not local:
        raise typer.BadParameter("Select --local to run the local runtime.")
    token = os.environ.get("METATABLES_LOCAL_TOKEN", "")
    if len(token) < 40 or not token.isascii():
        raise typer.BadParameter("Set METATABLES_LOCAL_TOKEN to a generated private token of at least 40 ASCII characters.")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen(128)
        os.environ.update({
            "LOCAL_MODE": "true",
            "METATABLES_RUNTIME_PROFILE": "local",
            "METATABLES_LOCAL_BIND_HOST": "127.0.0.1",
            "METATABLES_LOCAL_BIND_PORT": str(port),
            "METATABLES_LOCAL_LISTENER_FD": str(listener.fileno()),
        })
        from api.app.runtime import RuntimeConfig

        config = RuntimeConfig.from_environment()
        if migrate:
            from alembic import command
            from alembic.config import Config
            from api.backend.persistence.database import create_catalog_engine

            engine = create_catalog_engine()
            engine.dispose()
            migration_config = Config()
            migrations_dir = Path(import_module("api.backend.migrations").__file__).parent
            migration_config.set_main_option("script_location", str(migrations_dir))
            command.upgrade(migration_config, "head")
        import uvicorn
        from api.app.main import create_app

        typer.echo(f"Local MetaTables API: http://127.0.0.1:{port}")
        server = uvicorn.Server(uvicorn.Config(create_app(config), proxy_headers=False))
        server.run(sockets=[listener])
        if not server.started:
            raise typer.Exit(1)


@contextmanager
def _client_transport():
    """Configure only MetaTables models; do not redirect SDK platform calls."""
    root = os.environ.get("METATABLES_API_URL", "").rstrip("/")
    if not root:
        raise RuntimeError("Set METATABLES_API_URL to the MetaTables service API base URL.")
    from mainsequence.client.utils import loaders
    from mainsequence.cli.config import get_tokens

    tokens = get_tokens()
    access = str(tokens.get("access") or os.environ.get("MAINSEQUENCE_ACCESS_TOKEN") or "")
    refresh = str(tokens.get("refresh") or os.environ.get("MAINSEQUENCE_REFRESH_TOKEN") or "")
    if not access:
        raise RuntimeError("No MainSequence session. Run 'mainsequence login' first.")
    previous_provider = loaders.provider
    previous_auth_mode = os.environ.get("MAINSEQUENCE_AUTH_MODE")
    model_module = import_module("metatables.models")
    model_classes = tuple(getattr(model_module, name) for name in ("MetaTable", "TimeIndexMetaTable", "TimeIndexTableUpdate"))
    previous_roots = {cls: cls.ROOT_URL for cls in model_classes}
    try:
        os.environ["MAINSEQUENCE_AUTH_MODE"] = "jwt"
        loaders.use_jwt(access=access, refresh=refresh or None)
        for cls in model_classes:
            cls.ROOT_URL = root
        yield
    finally:
        loaders.provider = previous_provider
        if previous_auth_mode is None:
            os.environ.pop("MAINSEQUENCE_AUTH_MODE", None)
        else:
            os.environ["MAINSEQUENCE_AUTH_MODE"] = previous_auth_mode
        for cls, old_root in previous_roots.items():
            cls.ROOT_URL = old_root


def _execute(operation):
    try:
        with _client_transport():
            _print(operation())
    except Exception as exc:
        typer.echo(f"MetaTables: {exc}", err=True)
        raise typer.Exit(1) from exc


def _plain(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    return value


def _print(value: Any) -> None:
    payload = _plain(value)
    # JSON remains available globally for scripts; terminal output is concise.
    if _json_output or not isinstance(payload, list):
        typer.echo(json.dumps(payload, indent=2, default=str))
        return
    if not payload:
        typer.echo("No results.")
        return
    for item in payload:
        if isinstance(item, dict):
            typer.echo("  ".join(str(item.get(key) or "-") for key in ("uid", "identifier", "physical_table_name")))
        else:
            typer.echo(str(item))


def _filters(model: type, entries: list[str] | None, show: bool, data_source_uid: str | None) -> dict[str, Any]:
    if show:
        for row in build_cli_model_filter_rows(model):
            typer.echo("  ".join(row))
        raise typer.Exit()
    try:
        parsed = parse_cli_model_filters(model, entries)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--filter") from exc
    if data_source_uid:
        if "data_source__uid" in parsed and str(parsed["data_source__uid"]) != data_source_uid:
            raise typer.BadParameter("Conflicting data source filters.", param_hint="--data-source-uid")
        parsed["data_source__uid"] = data_source_uid
    return parsed


def _list(model: type, entries: list[str] | None, show: bool, data_source_uid: str | None, timeout: int | None) -> None:
    parsed = _filters(model, entries, show, data_source_uid)
    _execute(lambda: model.filter(timeout=timeout, **parsed))


@meta_table.command("list")
def meta_table_list(
    data_source_uid: str | None = typer.Option(None, "--data-source-uid"),
    filter_entries: list[str] | None = typer.Option(None, "--filter"),
    show_filters: bool = typer.Option(False, "--show-filters"),
    timeout: int | None = typer.Option(None, "--timeout"),
) -> None:
    _list(MetaTable, filter_entries, show_filters, data_source_uid, timeout)


@time_index_table.command("list")
def time_index_list(
    data_source_uid: str | None = typer.Option(None, "--data-source-uid"),
    filter_entries: list[str] | None = typer.Option(None, "--filter"),
    show_filters: bool = typer.Option(False, "--show-filters"),
    timeout: int | None = typer.Option(None, "--timeout"),
) -> None:
    _list(TimeIndexMetaTable, filter_entries, show_filters, data_source_uid, timeout)


def _register_basic(group: typer.Typer, model: type, name: str) -> None:
    @group.command("detail")
    def detail(uid: str = typer.Argument(...), timeout: int | None = typer.Option(None, "--timeout")) -> None:
        _execute(lambda: model.get(uid=uid, timeout=timeout))

    @group.command("run_query")
    def run_query(uid: str = typer.Argument(...), sql: str = typer.Argument(...), timeout: int | None = typer.Option(None, "--timeout")) -> None:
        _execute(lambda: model.get(uid=uid, timeout=timeout).run_query(sql, timeout=timeout))

    @group.command("can_view")
    def can_view(uid: str = typer.Argument(...), timeout: int | None = typer.Option(None, "--timeout")) -> None:
        _execute(lambda: model.get(uid=uid, timeout=timeout).can_view(timeout=timeout))

    @group.command("can_edit")
    def can_edit(uid: str = typer.Argument(...), timeout: int | None = typer.Option(None, "--timeout")) -> None:
        _execute(lambda: model.get(uid=uid, timeout=timeout).can_edit(timeout=timeout))

    def label_command(action: str):
        def command(
            uid: str = typer.Argument(...),
            labels: list[str] | None = typer.Option(None, "--label"),
            timeout: int | None = typer.Option(None, "--timeout"),
        ) -> None:
            values = [part.strip() for label in labels or [] for part in label.split(",") if part.strip()]
            if not values:
                raise typer.BadParameter("Provide at least one --label.")
            _execute(lambda: getattr(model.get(uid=uid, timeout=timeout), action)(values, timeout=timeout))
        return command

    for command_name, action in (("add-label", "add_label"), ("remove-label", "remove_label")):
        group.command(command_name)(label_command(action))
    if name == "meta-table":
        for command_name, action in (("add_label", "add_label"), ("remove_label", "remove_label")):
            group.command(command_name, hidden=True)(label_command(action))

    def sharing_command(action: str):
        def command(
            uid: str = typer.Argument(...),
            subject_uid: UUID = typer.Argument(...),
            timeout: int | None = typer.Option(None, "--timeout"),
        ) -> None:
            _execute(lambda: getattr(model.get(uid=uid, timeout=timeout), action)(subject_uid, timeout=timeout))
        return command

    for action in (
        "add_to_view", "add_to_edit", "remove_from_view", "remove_from_edit",
        "add_team_to_view", "add_team_to_edit", "remove_team_from_view", "remove_team_from_edit",
    ):
        group.command(action)(sharing_command(action))


_register_basic(meta_table, MetaTable, "meta-table")
_register_basic(time_index_table, TimeIndexMetaTable, "time-index-table")


@meta_table.command("delete")
def delete_meta_table(uid: str = typer.Argument(...), timeout: int | None = typer.Option(None, "--timeout")) -> None:
    _execute(lambda: MetaTable.get(uid=uid, timeout=timeout).delete(timeout=timeout))


@time_index_table.command("delete")
def delete_time_index_table(
    uid: str = typer.Argument(...),
    full_delete_selected: bool = typer.Option(False, "--full-delete-selected/--no-full-delete-selected"),
    full_delete_downstream_tables: bool = typer.Option(False, "--full-delete-downstream-tables/--no-full-delete-downstream-tables"),
    delete_with_no_table: bool = typer.Option(False, "--delete-with-no-table/--no-delete-with-no-table"),
    override_protection: bool = typer.Option(False, "--override-protection/--no-override-protection"),
    timeout: int | None = typer.Option(None, "--timeout"),
) -> None:
    _execute(lambda: TimeIndexMetaTable.get(uid=uid, timeout=timeout).delete(
        full_delete_selected=full_delete_selected,
        full_delete_downstream_tables=full_delete_downstream_tables,
        delete_with_no_table=delete_with_no_table,
        override_protection=override_protection,
        timeout=timeout,
    ))


@time_index_table.command("refresh-search-index")
def refresh_search_index(uid: str = typer.Argument(...), timeout: int | None = typer.Option(None, "--timeout")) -> None:
    _execute(lambda: TimeIndexMetaTable.get(uid=uid, timeout=timeout).refresh_table_search_index(timeout=timeout))


def _search(
    q: str, mode: str, data_source_uid: str | None, q_embedding: str | None,
    trigram_k: int, embed_k: int, w_trgm: float, w_emb: float, embedding_model: str,
    filter_entries: list[str] | None, show_filters: bool,
) -> None:
    if mode not in {"both", "description", "column"}:
        raise typer.BadParameter("Use description, column, or both.", param_hint="--mode")
    parsed = _filters(TimeIndexMetaTable, filter_entries, show_filters, data_source_uid)
    try:
        embedding = [float(item) for item in q_embedding.split(",")] if q_embedding else None
    except ValueError as exc:
        raise typer.BadParameter("Embedding must contain comma-separated numbers.", param_hint="--q-embedding") from exc
    def operation():
        result: dict[str, Any] = {"query": q, "mode": mode, "description": None, "column": None}
        if mode in {"both", "description"}:
            result["description"] = TimeIndexMetaTable.description_search(
                q, q_embedding=embedding, trigram_k=trigram_k, embed_k=embed_k,
                w_trgm=w_trgm, w_emb=w_emb, embedding_model=embedding_model, **parsed,
            )
        if mode in {"both", "column"}:
            result["column"] = TimeIndexMetaTable.column_search(q, **parsed)
        return result
    _execute(operation)


@time_index_table.command("search")
def search(
    q: str = typer.Argument(...),
    mode: str = typer.Option("description", "--mode"),
    data_source_uid: str | None = typer.Option(None, "--data-source-uid"),
    q_embedding: str | None = typer.Option(None, "--q-embedding"),
    trigram_k: int = typer.Option(200, "--trigram-k"),
    embed_k: int = typer.Option(200, "--embed-k"),
    w_trgm: float = typer.Option(0.65, "--w-trgm"),
    w_emb: float = typer.Option(0.35, "--w-emb"),
    embedding_model: str = typer.Option("default", "--embedding-model"),
    filter_entries: list[str] | None = typer.Option(None, "--filter"),
    show_filters: bool = typer.Option(False, "--show-filters"),
) -> None:
    _search(q, mode, data_source_uid, q_embedding, trigram_k, embed_k, w_trgm, w_emb, embedding_model, filter_entries, show_filters)


@time_index_table.command("description-search", hidden=True)
def description_search(
    q: str = typer.Argument(...),
    data_source_uid: str | None = typer.Option(None, "--data-source-uid"),
    q_embedding: str | None = typer.Option(None, "--q-embedding"),
    trigram_k: int = typer.Option(200, "--trigram-k"),
    embed_k: int = typer.Option(200, "--embed-k"),
    w_trgm: float = typer.Option(0.65, "--w-trgm"),
    w_emb: float = typer.Option(0.35, "--w-emb"),
    embedding_model: str = typer.Option("default", "--embedding-model"),
    filter_entries: list[str] | None = typer.Option(None, "--filter"),
    show_filters: bool = typer.Option(False, "--show-filters"),
) -> None:
    _search(q, "description", data_source_uid, q_embedding, trigram_k, embed_k, w_trgm, w_emb, embedding_model, filter_entries, show_filters)


@time_index_table.command("column-search", hidden=True)
def column_search(
    q: str = typer.Argument(...),
    data_source_uid: str | None = typer.Option(None, "--data-source-uid"),
    filter_entries: list[str] | None = typer.Option(None, "--filter"),
    show_filters: bool = typer.Option(False, "--show-filters"),
) -> None:
    _search(q, "column", data_source_uid, None, 200, 200, 0.65, 0.35, "default", filter_entries, show_filters)


@updates.command("list")
def list_updates(
    code_repository_id: str | None = typer.Argument(None),
    filter_entries: list[str] | None = typer.Option(None, "--filter"),
    show_filters: bool = typer.Option(False, "--show-filters"),
    timeout: int | None = typer.Option(None, "--timeout"),
) -> None:
    if show_filters:
        typer.echo("code_repository_uid  exact  resolved from current Git repository")
        raise typer.Exit()
    if filter_entries:
        raise typer.BadParameter("No additional filters are supported.", param_hint="--filter")
    from mainsequence.code_repository_context import require_code_repository_branch_context
    try:
        with _client_transport():
            branch = require_code_repository_branch_context("metatables code-repository time-index-table-updates list")
        branch_uid = getattr(branch, "code_repository_branch_uid", None) or getattr(branch, "branch_uid", None)
        repository_uid = getattr(branch, "code_repository_uid", None)
        if code_repository_id and str(repository_uid) != code_repository_id:
            raise ValueError("CodeRepository UID does not match the current Git context.")
        if not branch_uid:
            raise ValueError("Current Git context has no CodeRepository branch UID.")
        # This filter belongs to the MetaTables service, not the old Django branch action.
        _execute(lambda: TimeIndexTableUpdate.filter(timeout=timeout, code_repository_branch__uid=str(branch_uid)))
    except Exception as exc:
        typer.echo(f"MetaTables: {exc}", err=True)
        raise typer.Exit(1) from exc


# Migration lifecycle commands need the same new-service transport as table
# commands. Scaffold is local and intentionally does not require a session.
for _migration_command in migrations.registered_commands:
    if _migration_command.name == "scaffold":
        continue
    _original_callback = _migration_command.callback

    def _with_transport(callback):
        @wraps(callback)
        def wrapped(*args, **kwargs):
            with _client_transport():
                return callback(*args, **kwargs)
        return wrapped

    _migration_command.callback = _with_transport(_original_callback)


if __name__ == "__main__":
    app()
