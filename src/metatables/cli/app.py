"""MetaTables command line interface.

The table commands call this package's client models. The SDK supplies
authentication, identity, platform Secrets, and Git source context.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
from typing import Any
from uuid import UUID

import typer


class _ModelProxy:
    """Resolve the client models only when a command needs them."""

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
credentials = typer.Typer(help="Admin-only local credential initialization, import and key rotation")
app.add_typer(credentials, name="credentials")
runtime = typer.Typer(help="Inspect and explicitly initialize the API runtime")
app.add_typer(runtime, name="runtime")
admin = typer.Typer(help="Manage the reusable local Admin installation")
app.add_typer(admin, name="admin")
_json_output = False


def _credential_command(operation, database, configuration, **options):
    from metatables.api.app import credential_admin
    from metatables.api.backend.integrations.credential_store import CredentialStoreError
    try:
        result = getattr(credential_admin, operation)(database, configuration, **options)
        typer.echo("Credential operation completed." if result is None else f"Credentials processed: {result}")
    except CredentialStoreError as exc:
        typer.echo(exc.message, err=True)
        raise typer.Exit(1) from None
    except Exception:
        typer.echo("Credential operation failed. Check admin admission, catalog migrations, key access and database connectivity.", err=True)
        raise typer.Exit(1) from None


@credentials.command("initialize")
def initialize_credentials(database: Path = typer.Option(..., "--database"), configuration: Path = typer.Option(Path("configuration.yaml"), "--configuration")):
    """Initialize the local key after explicit catalog migrations."""
    _credential_command("initialize", database, configuration)


@credentials.command("rotate-key")
def rotate_credential_key(key_id: str = typer.Argument(...), database: Path = typer.Option(..., "--database"), configuration: Path = typer.Option(Path("configuration.yaml"), "--configuration"), batch_size: int = typer.Option(100, "--batch-size", min=1, max=1000)):
    """Resume local key rotation; keep old keys for retained backups."""
    _credential_command("rotate", database, configuration, key_id=key_id, batch_size=batch_size)


@credentials.command("import-sdk")
def import_sdk_credentials(database: Path = typer.Option(..., "--database"), configuration: Path = typer.Option(Path("configuration.yaml"), "--configuration")):
    """Explicitly import existing SDK references into this local catalog."""
    _credential_command("import_sdk", database, configuration)


@credentials.command("remove-unused")
def remove_unused_credential(uid: UUID = typer.Argument(...), database: Path = typer.Option(..., "--database"), configuration: Path = typer.Option(Path("configuration.yaml"), "--configuration")):
    """Delete one unreferenced local credential; never deletes an SDK Secret."""
    _credential_command("remove_unused", database, configuration, uid=uid)


@app.callback()
def main(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output."),
    local: bool = typer.Option(False, "--local", help="Connect to this project’s running local API."),
) -> None:
    global _json_output
    _json_output = json_output
    ctx.obj = {"json_output": json_output}
    if local:
        from metatables.local_connection import configure_local_client
        previous = {key: os.environ.get(key) for key in ("METATABLES_API_URL", "METATABLES_LOCAL_TOKEN")}
        try:
            url = configure_local_client()
        except RuntimeError as exc:
            raise typer.BadParameter(str(exc)) from None
        def restore():
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        ctx.call_on_close(restore)
        from metatables.endpoint import ApiEndpoint, api_endpoint_scope
        ctx.with_resource(api_endpoint_scope(ApiEndpoint(url)))


@app.command("copy-metatables-skills")
def copy_metatables_skills(
    path: Path = typer.Option(Path("."), "--path", help="Consuming project directory; defaults to the current directory."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show the copy plan without writing to the project."),
) -> None:
    """Copy packaged client skills into a consuming project's .agents/skills/metatables/."""
    from .skills import copy_client_skills

    try:
        payload = copy_client_skills(path, dry_run=dry_run)
    except (OSError, RuntimeError, ValueError, ImportError) as exc:
        if _json_output:
            typer.echo(json.dumps({"error": str(exc), "dry_run": dry_run}))
        else:
            typer.echo(f"MetaTables: {exc}", err=True)
        raise typer.Exit(2) from exc
    if _json_output:
        _print(payload)
    else:
        action = "Would update" if dry_run else "Updated"
        typer.echo(f"{action} {payload['updated_count']} client skills in {payload['destination_root']} (MetaTables {payload['pinned_version']}).")
        for skill in payload["updated"]:
            typer.echo(f"  {skill['name']}")


@app.command("init")
def init_project(
    local: bool = typer.Option(False, "--local"),
    configuration: Path | None = typer.Option(None, "--configuration"),
) -> None:
    """Enable local development in this application's Git checkout."""
    if not local:
        raise typer.BadParameter("Select --local to initialize local development.")
    from .project import init_local
    try:
        path = init_local(configuration)
    except (RuntimeError, OSError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from None
    typer.echo(f"Local configuration: {path}\nNext: mainsequence login, then metatables serve --local --admin.\nDatabase initialization remains explicit.")


@app.command("serve")
def serve(
    local: bool = typer.Option(False, "--local", help="Run the standalone local runtime."),
    port: int = typer.Option(18473, "--port", min=1, max=65535),
    configuration: Path | None = typer.Option(None, "--configuration"),
    admin: bool = typer.Option(False, "--admin", help="Run Admin through its Vite development server."),
    admin_path: Path | None = typer.Option(None, "--admin-path", help="Use an existing prepared Admin checkout."),
    admin_port: int = typer.Option(19473, "--admin-port", min=1, max=65535),
    open_browser: bool = typer.Option(True, "--open-browser/--no-open-browser"),
    sdk_session_source: str = typer.Option("cli", "--sdk-session-source", help="cli or vscode"),
) -> None:
    """Launch the installed API and optionally the reusable local Admin."""
    if not local:
        raise typer.BadParameter("Select --local to run the local runtime.")
    from contextlib import ExitStack

    from metatables.api.app.configuration import DeploymentConfiguration
    from metatables.local_connection import project_root

    from .admin_install import admin_installation
    from .local import launch
    from .local import sdk_session_environment as sdk_session_env
    try:
        root = project_root()
        selected = (configuration or root / "configuration.yaml").resolve()
        DeploymentConfiguration.load(selected).require_development()
        from metatables.runtime_context import local_source_descriptor
        from metatables.sdk_compat import require_sdk_capabilities

        from .local import check_ports
        require_sdk_capabilities(server=True)
        local_source_descriptor()  # Validate commit, origin and independent Git context.
        check_ports([port, admin_port] if admin or admin_path else [port])
        # Fail before installing Admin if the selected SDK session is unavailable.
        sdk_session_env(sdk_session_source, project_dir=root)
        with ExitStack() as stack:
            frontend = stack.enter_context(admin_installation(admin_path)) if admin or admin_path else None
            result = launch(project_dir=root, admin_dir=frontend, api_port=port,
                            admin_port=admin_port, configuration=selected,
                            sdk_session_source=sdk_session_source, open_browser=open_browser)
    except (RuntimeError, OSError, ValueError) as exc:
        typer.echo(f"MetaTables: {exc}", err=True)
        raise typer.Exit(1) from None
    if result:
        raise typer.Exit(result)


@admin.command("repair")
def repair_admin_command() -> None:
    """Explicitly reinstall the pinned Admin revision; refuse while it is in use."""
    from .admin_install import repair_admin
    try:
        typer.echo(f"Admin repaired: {repair_admin()}")
    except (RuntimeError, OSError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from None


@runtime.command("status")
def runtime_status() -> None:
    """Read bootstrap state and effective runtime, including before initialization."""
    from metatables.runtime import get_runtime_status
    _execute(get_runtime_status)


@runtime.command("initialize")
def runtime_initialize() -> None:
    """Explicitly apply the selected API's system migrations."""
    from metatables.runtime import initialize_runtime
    _execute(initialize_runtime)


@runtime.command("upgrade")
def runtime_upgrade() -> None:
    """Apply this package's system migrations to the active hosted runtime before a rollout."""
    _execute(_upgrade_runtime)


def _upgrade_runtime() -> dict:
    from uuid import UUID

    from metatables.endpoint import ApiNotDeployedError
    from metatables.runtime import get_runtime_status
    try:
        context = get_runtime_status()
    except ApiNotDeployedError as exc:
        return {"status": "skipped", "reason": str(exc)}
    if context.get("local_mode"):
        raise RuntimeError("Upgrade applies to a hosted runtime; use Settings or 'metatables --local runtime initialize'.")
    if not context.get("is_admin"):
        raise RuntimeError("Upgrading the runtime requires an admin caller.")
    bootstrap = context.get("bootstrap") or {}
    if not bootstrap.get("active"):
        return {"status": "skipped", "reason": "The API has no active runtime; initialize it from Settings."}
    if not bootstrap.get("candidate"):
        raise RuntimeError("The API did not return its runtime DataSource configuration.")
    from metatables.api.app.bootstrap import upgrade_selected_runtime
    return upgrade_selected_runtime(bootstrap["candidate"], bootstrap.get("selected_source_uid"),
                                    UUID(context["user_uid"]))


@contextmanager
def _client_transport():
    """Configure only MetaTables models; do not redirect SDK platform calls."""
    from urllib.parse import urlsplit

    from metatables.endpoint import api_endpoint_scope
    target = urlsplit(os.environ.get("METATABLES_API_URL", ""))
    if os.environ.get("METATABLES_LOCAL_TOKEN") and target.scheme == "http" and target.hostname == "127.0.0.1":
        with api_endpoint_scope():
            yield
        return
    if os.environ.get("MAINSEQUENCE_AUTH_MODE") in {"runtime_credential", "session_jwt"}:
        # Deployed runtimes and Main Sequence Jobs keep their platform-issued auth.
        with api_endpoint_scope():
            yield
        return
    from mainsequence.cli.config import get_tokens
    from mainsequence.client.utils import loaders

    from metatables.endpoint import api_endpoint_scope

    tokens = get_tokens()
    access = str(tokens.get("access") or os.environ.get("MAINSEQUENCE_ACCESS_TOKEN") or "")
    refresh = str(tokens.get("refresh") or os.environ.get("MAINSEQUENCE_REFRESH_TOKEN") or "")
    if not access:
        raise RuntimeError("No MainSequence session. Run 'mainsequence login' first.")
    previous_provider = loaders.provider
    previous_auth_mode = os.environ.get("MAINSEQUENCE_AUTH_MODE")
    try:
        os.environ["MAINSEQUENCE_AUTH_MODE"] = "jwt"
        loaders.use_jwt(access=access, refresh=refresh or None)
        with api_endpoint_scope():
            yield
    finally:
        loaders.provider = previous_provider
        if previous_auth_mode is None:
            os.environ.pop("MAINSEQUENCE_AUTH_MODE", None)
        else:
            os.environ["MAINSEQUENCE_AUTH_MODE"] = previous_auth_mode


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


def _unsupported(operation: str) -> None:
    typer.echo(f"MetaTables: {operation} has no public API endpoint. See docs/reference/capabilities.md.", err=True)
    raise typer.Exit(2)


def _register_basic(group: typer.Typer, model: type, name: str) -> None:
    @group.command("detail")
    def detail(uid: str = typer.Argument(...), timeout: int | None = typer.Option(None, "--timeout")) -> None:
        _execute(lambda: model.get(uid=uid, timeout=timeout))

    @group.command("run_query")
    def run_query(uid: str = typer.Argument(...), sql: str = typer.Argument(...), timeout: int | None = typer.Option(None, "--timeout")) -> None:
        _execute(lambda: model.get(uid=uid, timeout=timeout).run_query(sql, timeout=timeout))

    @group.command("can_view", hidden=True)
    def can_view(uid: str = typer.Argument(...), timeout: int | None = typer.Option(None, "--timeout")) -> None:
        _unsupported("can_view")

    @group.command("can_edit", hidden=True)
    def can_edit(uid: str = typer.Argument(...), timeout: int | None = typer.Option(None, "--timeout")) -> None:
        _unsupported("can_edit")

    def label_command(action: str):
        def command(
            uid: str = typer.Argument(...),
            labels: list[str] | None = typer.Option(None, "--label"),
            timeout: int | None = typer.Option(None, "--timeout"),
        ) -> None:
            values = [part.strip() for label in labels or [] for part in label.split(",") if part.strip()]
            if not values:
                raise typer.BadParameter("Provide at least one --label.")
            _unsupported(action)
        return command

    for command_name, action in (("add-label", "add_label"), ("remove-label", "remove_label")):
        group.command(command_name, hidden=True)(label_command(action))
    if name == "meta-table":
        for command_name, action in (("add_label", "add_label"), ("remove_label", "remove_label")):
            group.command(command_name, hidden=True)(label_command(action))

    def sharing_command(action: str):
        def command(
            uid: str = typer.Argument(...),
            subject_uid: UUID = typer.Argument(...),
            timeout: int | None = typer.Option(None, "--timeout"),
        ) -> None:
            _unsupported(action)
        return command

    for action in (
        "add_to_view", "add_to_edit", "remove_from_view", "remove_from_edit",
        "add_team_to_view", "add_team_to_edit", "remove_team_from_view", "remove_team_from_edit",
    ):
        group.command(action, hidden=True)(sharing_command(action))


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


@time_index_table.command("refresh-search-index", hidden=True)
def refresh_search_index(uid: str = typer.Argument(...), timeout: int | None = typer.Option(None, "--timeout")) -> None:
    _unsupported("refresh-search-index")


def _search(
    q: str, mode: str, data_source_uid: str | None, q_embedding: str | None,
    trigram_k: int, embed_k: int, w_trgm: float, w_emb: float, embedding_model: str,
    filter_entries: list[str] | None, show_filters: bool,
) -> None:
    if mode not in {"both", "description", "column"}:
        raise typer.BadParameter("Use description, column, or both.", param_hint="--mode")
    if mode != "column":
        raise typer.BadParameter("Description search is not available. Use --mode column.", param_hint="--mode")
    if (q_embedding is not None or trigram_k != 200 or embed_k != 200
            or w_trgm != 0.65 or w_emb != 0.35 or embedding_model != "default"):
        raise typer.BadParameter("Embedding search options are not available for column search.")
    parsed = _filters(TimeIndexMetaTable, filter_entries, show_filters, data_source_uid)
    _execute(lambda: {
        "query": q, "mode": "column", "description": None,
        "column": TimeIndexMetaTable.column_search(q, **parsed),
    })


@time_index_table.command("search")
def search(
    q: str = typer.Argument(...),
    mode: str = typer.Option("column", "--mode"),
    data_source_uid: str | None = typer.Option(None, "--data-source-uid"),
    q_embedding: str | None = typer.Option(None, "--q-embedding", hidden=True),
    trigram_k: int = typer.Option(200, "--trigram-k", hidden=True),
    embed_k: int = typer.Option(200, "--embed-k", hidden=True),
    w_trgm: float = typer.Option(0.65, "--w-trgm", hidden=True),
    w_emb: float = typer.Option(0.35, "--w-emb", hidden=True),
    embedding_model: str = typer.Option("default", "--embedding-model", hidden=True),
    filter_entries: list[str] | None = typer.Option(None, "--filter"),
    show_filters: bool = typer.Option(False, "--show-filters"),
) -> None:
    _search(q, mode, data_source_uid, q_embedding, trigram_k, embed_k, w_trgm, w_emb, embedding_model, filter_entries, show_filters)


@time_index_table.command("description-search", hidden=True)
def description_search(
    q: str = typer.Argument(...),
    data_source_uid: str | None = typer.Option(None, "--data-source-uid"),
    q_embedding: str | None = typer.Option(None, "--q-embedding", hidden=True),
    trigram_k: int = typer.Option(200, "--trigram-k", hidden=True),
    embed_k: int = typer.Option(200, "--embed-k", hidden=True),
    w_trgm: float = typer.Option(0.65, "--w-trgm", hidden=True),
    w_emb: float = typer.Option(0.35, "--w-emb", hidden=True),
    embedding_model: str = typer.Option("default", "--embedding-model", hidden=True),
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
        typer.echo("Updates are scoped by the active API runtime.")
        raise typer.Exit()
    if filter_entries:
        raise typer.BadParameter("No additional filters are supported.", param_hint="--filter")
    if code_repository_id:
        raise typer.BadParameter("Use the active API scope; repository UID selection is no longer supported.")
    _execute(lambda: TimeIndexTableUpdate.filter(timeout=timeout))


# Migration commands currently either author offline files or fail before
# transport. Reintroduce request transport only with API-mediated execution.


if __name__ == "__main__":
    app()
