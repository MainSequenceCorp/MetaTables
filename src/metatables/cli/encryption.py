"""Keyrings for application-encrypted columns, and re-encryption after rotation (ADR 0025).

The commands print keyring values; the person creates or updates the Secret
themselves. The client never creates or changes a Secret.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import typer

encryption = typer.Typer(help="Keyrings for application-encrypted columns (ADR 0025)")


def _keyring_module():
    from importlib import import_module

    return import_module("metatables.models.encryption")


@encryption.command("new-keyring")
def new_keyring(key_id: str | None = typer.Option(None, "--key-id", help="Key id; defaults to the current month.")):
    """Print a fresh keyring to store as the application's key Secret."""
    module = _keyring_module()
    typer.echo(module.Keyring.new(key_id).render())


@encryption.command("rotate")
def rotate(
    secret: str | None = typer.Argument(None, help="Secret to read the current keyring from."),
    from_file: Path | None = typer.Option(None, "--from-file", help="Read the current keyring from a file instead ('-' for stdin)."),
    key_id: str | None = typer.Option(None, "--key-id", help="New active key id; defaults to the current month."),
):
    """Print the keyring with a new active key added; old keys stay for reads until re-encryption."""
    module = _keyring_module()
    if from_file is not None:
        text = sys.stdin.read() if str(from_file) == "-" else from_file.read_text()
        current = module.Keyring.parse(text, secret=secret)
    elif secret:
        current = module.keyring_for_secret(secret)
    else:
        raise typer.BadParameter("Pass the Secret name or --from-file.")
    typer.echo(current.rotated(key_id).render())


@encryption.command("re-encrypt")
def re_encrypt(
    table: str = typer.Option(..., "--table", help="MetaTable UID whose encrypted columns to rewrite."),
    batch_size: int = typer.Option(500, "--batch-size", min=1, max=10000),
    dry_run: bool = typer.Option(False, "--dry-run", help="Count rows under old keys; change nothing."),
):
    """Rewrite every value under the active key; resumable, rewrites only rows under old keys."""
    result = re_encrypt_table(table, batch_size=batch_size, dry_run=dry_run)
    typer.echo(json.dumps(result))


def re_encrypt_table(table_uid: str, *, batch_size: int = 500, dry_run: bool = False) -> dict:
    """Re-encrypt the encrypted columns of one table under their keyrings' active keys.

    Rows are read in bounded pages by their key columns (primary key, or the
    time-index grain) and each row still under an old key is rewritten with one
    compiled UPDATE through the API, so the database enforces the caller's grants.
    """
    from sqlalchemy import Column, MetaData, Table, bindparam

    from metatables.compiled_sql.v1 import compile_sqlalchemy_statement
    from metatables.models.meta_table import MetaTable
    from metatables.models.time_index import TimeIndexMetaTable

    module = _keyring_module()
    meta_table = MetaTable.get_by_uid(table_uid)
    if meta_table.time_indexed:
        meta_table = TimeIndexMetaTable.get_by_uid(table_uid)
    encrypted = module.encrypted_columns(meta_table)
    if not encrypted:
        return {"table": str(meta_table.uid), "encrypted_columns": [], "rewritten": 0, "scanned": 0}
    keys = [c.name for c in meta_table.columns if c.primary_key]
    if not keys:
        profile = getattr(meta_table, "time_indexed_profile", None)
        keys = [str(name) for name in (getattr(profile, "index_names", None) or [])]
    if not keys:
        raise typer.BadParameter("The table has no primary key or time-index grain to address rows by.")
    # A real Table, so the compiler's schema translation applies on SQLite and SQL Server.
    physical = Table(meta_table.physical_table_name, MetaData(), *(Column(name) for name in [*keys, *encrypted]),
                     schema=meta_table.physical_schema or None)
    keyrings = {name: module.keyring_for_secret(secret) for name, secret in encrypted.items()}
    scanned = rewritten = 0
    offset = 0
    while True:
        page = MetaTable._post_action(
            f"{meta_table._public_uid()}/read",
            dict(columns=[*keys, *encrypted], filters=[], order_by=[{"column": name, "direction": "asc"} for name in keys],
                 limit=batch_size, offset=offset, statement_timeout_ms=60000),
        )
        rows = page.get("rows") or []
        for row in rows:
            scanned += 1
            changes = {}
            for name, keyring in keyrings.items():
                value = row.get(name)
                if module.is_envelope(value) and module.envelope_key_id(value) != keyring.active:
                    context = module.column_context(meta_table.physical_table_name, name)
                    plaintext = module.decrypt_value(value, keyring=keyring, context=context)
                    changes[name] = module.encrypt_value(plaintext, keyring=keyring, context=context)
            if not changes:
                continue
            rewritten += 1
            if dry_run:
                continue
            statement = physical.update().values(**{name: bindparam(f"v_{name}", changes[name]) for name in changes})
            for name in keys:
                statement = statement.where(physical.c[name] == bindparam(f"k_{name}", row[name]))
            MetaTable.execute_operation(compile_sqlalchemy_statement(
                statement, operation="update", data_source_uid=str(meta_table.data_source_uid)))
        if not page.get("has_more") or not rows:
            break
        offset += len(rows)
    return {"table": str(meta_table.uid), "encrypted_columns": sorted(encrypted), "scanned": scanned,
            "rewritten": rewritten, "dry_run": dry_run}
