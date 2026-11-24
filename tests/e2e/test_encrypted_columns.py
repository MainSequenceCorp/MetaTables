"""Application-encrypted columns through the real client and API (ADR 0025).

The application migrates a model with `EncryptedString` columns, writes rows
through compiled SQL and chunked uploads, and reads them back. The API, raw
SQL and the database only ever see envelopes; the API refuses plaintext.
"""

from __future__ import annotations

import base64
import gzip
import importlib
import json
import sys

import pandas as pd
import pytest
import requests
from sqlalchemy import MetaData, select

from metatables import MetaTable, TimeIndexMetaTable, TimeIndexTableUpdate, decrypt_values
from metatables.cli.encryption import re_encrypt_table
from metatables.client.runtime_context import get_runtime_context
from metatables.compiled_sql.v1 import compile_sqlalchemy_statement
from metatables.migrations.scaffold import scaffold_migration_package
from metatables.models.encryption import EncryptionError, Keyring, is_envelope, set_keyring_source
from tests.e2e.test_application_owned_migrations import author, forget
from tests.e2e.test_sqlite_runtime import api_runtime as api_runtime

PACKAGE = "vault_app"
SECRET = "VAULT_KEY"
MODELS = '''
from datetime import datetime
from sqlalchemy import DateTime, Integer, MetaData, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from metatables import EncryptedString, PlatformManagedMetaTable, PlatformTimeIndexMetaTable


class Base(DeclarativeBase):
    metadata = MetaData()


class Credential(PlatformManagedMetaTable, Base):
    __tablename__ = "vault_app_credential"
    __metatable_identifier__ = "vault_app.credential"
    __metatable_namespace__ = "vault_app"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(40), nullable=False)
    api_key: Mapped[str | None] = mapped_column(
        {API_KEY_TYPE}, info={"label": "API key", "description": "Key presented to the broker."}
    )


class Token(PlatformTimeIndexMetaTable, Base):
    __tablename__ = "vault_app_token"
    __metatable_identifier__ = "vault_app.token"
    __metatable_namespace__ = "vault_app"
    __time_index_name__ = "time_index"
    __index_names__ = ["time_index", "service"]
    time_index: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    service: Mapped[str] = mapped_column(String(40), nullable=False)
    token: Mapped[str | None] = mapped_column(EncryptedString(secret="VAULT_KEY"))
'''


def write_application(root, *, encrypted=True):
    api_key_type = 'EncryptedString(secret="VAULT_KEY")' if encrypted else "String(200)"
    (root / "src" / PACKAGE / "models.py").write_text(MODELS.replace("{API_KEY_TYPE}", api_key_type))


@pytest.fixture
def application(tmp_path, monkeypatch):
    scaffold = scaffold_migration_package(
        code_repository_root=tmp_path, package=PACKAGE, module=f"{PACKAGE}.migrations", namespace=PACKAGE,
        metadata_ref=f"{PACKAGE}.models:Base.metadata", alembic_version_schema=None,
        alembic_version_table_name=f"{PACKAGE}_version", alembic_version_identifier=f"{PACKAGE}.version",
    )
    (scaffold.root.parent / "__init__.py").touch()
    write_application(tmp_path)
    (scaffold.root / "registry.py").write_text(
        f"from {PACKAGE}.models import Credential, Token\n"
        "def metatable_provider_models():\n    return [Credential, Token]\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    yield importlib.import_module(f"{PACKAGE}.migrations").migration
    forget([PACKAGE])


@pytest.fixture
def keyrings():
    rings = {SECRET: Keyring.new("2026-10")}

    def source(name):
        if name not in rings:
            raise EncryptionError(f"The Secret {name} is not readable.", code="secret_unavailable", secret=name)
        return rings[name].render()

    set_keyring_source(source)
    try:
        yield rings
    finally:
        set_keyring_source(None)


def chunk(rows):
    return base64.b64encode(gzip.compress(json.dumps(rows).encode(), mtime=0)).decode("ascii")


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_encrypted_columns_round_trip_through_client_and_stay_opaque_elsewhere(
    api_runtime, application, keyrings, tmp_path
):
    from metatables.migrations.runner import run_migration

    author(application)
    assert run_migration(f"{PACKAGE}.migrations:migration")["migrated"]
    models = sys.modules[f"{PACKAGE}.models"]

    # The catalog records the protection; the Secret was never needed to migrate.
    credential = MetaTable.get(identifier="vault_app.credential")
    columns = {column.name: column for column in credential.columns}
    assert columns["api_key"].encryption.secret == SECRET and columns["name"].encryption is None
    assert next(c for c in credential.table_contract["columns"] if c["name"] == "api_key")["encryption"] == {"secret": SECRET}
    assert credential.physical_table_name == "vault_app_credential"

    # A compiled insert through the model's column leaves the process encrypted.
    physical = models.Credential.__table__.to_metadata(MetaData(), schema=None)
    source_uid = str(credential.data_source_uid)
    for row in ({"id": 1, "name": "broker", "api_key": "hunter2"}, {"id": 2, "name": "bank", "api_key": None}):
        result = MetaTable.execute_operation(compile_sqlalchemy_statement(
            physical.insert().values(**row), operation="insert", data_source_uid=source_uid))
        assert result["ok"], result

    # Raw SQL, the Analyst's path, sees envelopes; the client's reads decrypt them.
    raw = credential.run_query(f'SELECT id, api_key FROM "{credential.physical_table_name}" ORDER BY id')
    assert raw["ok"], raw
    assert is_envelope(raw["results"][0]["api_key"]) and "hunter2" not in json.dumps(raw)
    assert raw["results"][1]["api_key"] is None
    assert decrypt_values([r["api_key"] for r in raw["results"]], secret=SECRET,
                          table=credential.physical_table_name, column="api_key") == ["hunter2", None]
    page = credential.read_rows(order_by=[{"column": "id", "direction": "asc"}])
    assert [row["api_key"] for row in page["rows"]] == ["hunter2", None] and "undecrypted_columns" not in page
    selected = MetaTable.execute_operation(compile_sqlalchemy_statement(
        select(physical.c.id, physical.c.api_key).order_by(physical.c.id), operation="select",
        data_source_uid=source_uid))
    assert is_envelope(selected["rows"][0]["api_key"]), "execute_operation returns rows as the API sends them"
    assert credential.run_query(
        f'SELECT COUNT(*) AS n FROM "{credential.physical_table_name}" WHERE api_key = \'hunter2\'')["results"][0]["n"] == 0

    # A reader without the Secret still gets the row, with the column left sealed.
    envelope = raw["results"][0]["api_key"]
    set_keyring_source(lambda name: (_ for _ in ()).throw(
        EncryptionError("forbidden", code="secret_unavailable", secret=name)))
    page = credential.read_rows(order_by=[{"column": "id", "direction": "asc"}])
    assert page["rows"][0]["api_key"] == envelope and page["undecrypted_columns"] == ["api_key"]
    set_keyring_source(lambda name: keyrings[name].render())

    # Time-index uploads encrypt before the frame leaves the process; reads decrypt.
    token_table = TimeIndexMetaTable.get(identifier="vault_app.token")
    update = TimeIndexTableUpdate.get_or_create(
        update_hash="tokens_v1", output_table_uid=str(token_table.uid),
        build_configuration={"configuration_schema_version": 2,
                             "table_updater_class_import_path": {"module": "vault_app", "qualname": "Tokens"}},
    )
    assert isinstance(update.output_table, TimeIndexMetaTable)
    frame = pd.DataFrame([
        {"time_index": "2026-10-01T00:00:00Z", "service": "broker", "token": "tok-1"},
        {"time_index": "2026-10-02T00:00:00Z", "service": "broker", "token": "tok-2"},
    ])
    TimeIndexTableUpdate.post_data_frame_in_chunks(
        frame, table_update=update, index_names=["time_index", "service"], time_index_name="time_index")
    stored = token_table.run_query(f'SELECT token FROM "{token_table.physical_table_name}" ORDER BY time_index')
    assert all(is_envelope(row["token"]) for row in stored["results"]) and "tok-1" not in json.dumps(stored)
    read = token_table.get_data_between_dates_from_api()
    assert sorted(read["token"]) == ["tok-1", "tok-2"] and read.attrs["undecrypted_columns"] == []
    assert sorted(batch["token"].iloc[0] for batch in token_table.iter_batches(page_size=1)) == ["tok-1", "tok-2"]

    # The API refuses a plaintext upload to an encrypted column; it holds no key to fix it.
    response = requests.post(
        f"{api_runtime.url}/time-index-table-updates/{update.uid}/insert-data-into-table/",
        headers=api_runtime.headers(),
        json={"data": chunk([{"time_index": "2026-10-03T00:00:00Z", "service": "broker", "token": "plain"}]),
              "overwrite": False, "chunk_index": 0, "total_chunks": 1},
        timeout=10,
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "plaintext_in_encrypted_column"
    assert token_table.run_query(f'SELECT COUNT(*) AS n FROM "{token_table.physical_table_name}"')["results"][0]["n"] == 2

    # Rotation: a new active key, then re-encryption rewrites only rows under old keys.
    keyrings[SECRET] = keyrings[SECRET].rotated("2026-11")
    set_keyring_source(lambda name: keyrings[name].render())
    first = re_encrypt_table(str(credential.uid), batch_size=1)
    assert (first["scanned"], first["rewritten"]) == (2, 1)
    assert re_encrypt_table(str(credential.uid))["rewritten"] == 0
    rewritten = credential.run_query(f'SELECT api_key FROM "{credential.physical_table_name}" WHERE id = 1')
    assert rewritten["results"][0]["api_key"].startswith("mt1.2026-11.")
    assert credential.read_rows()["rows"][0]["api_key"] == "hunter2"
    tokens = re_encrypt_table(str(token_table.uid))
    assert (tokens["scanned"], tokens["rewritten"]) == (2, 2)
    assert sorted(token_table.get_data_between_dates_from_api()["token"]) == ["tok-1", "tok-2"]

    # The model decides: dropping EncryptedString clears the catalog's mark at the next upgrade.
    write_application(tmp_path, encrypted=False)
    forget([PACKAGE])
    migration = importlib.import_module(f"{PACKAGE}.migrations").migration
    result = run_migration(migration)
    assert result["ok"] and not result["migrated"]
    assert MetaTable.get_by_uid(credential.uid).columns[2].encryption is None
    assert MetaTable.get_by_uid(token_table.uid).columns[2].encryption.secret == SECRET


@pytest.mark.parametrize("api_runtime", ["sqlite"], indirect=True)
def test_writes_fail_closed_when_the_secret_is_unavailable(api_runtime, application, keyrings):
    from metatables.migrations.runner import run_migration

    author(application)
    assert run_migration(f"{PACKAGE}.migrations:migration")["migrated"]
    models = sys.modules[f"{PACKAGE}.models"]
    credential = MetaTable.get(identifier="vault_app.credential")
    physical = models.Credential.__table__.to_metadata(MetaData(), schema=None)
    del keyrings[SECRET]
    with pytest.raises(EncryptionError) as refused:
        compile_sqlalchemy_statement(physical.insert().values(id=1, name="x", api_key="hunter2"),
                                     operation="insert", data_source_uid=str(credential.data_source_uid))
    assert refused.value.code == "secret_unavailable" and "hunter2" not in str(refused.value)
    assert credential.run_query(f'SELECT COUNT(*) AS n FROM "{credential.physical_table_name}"')["results"][0]["n"] == 0
