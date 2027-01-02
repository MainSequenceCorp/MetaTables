"""Application-encrypted columns: envelopes, keyrings, the column type and contracts (ADR 0025)."""

from __future__ import annotations

import json

import pandas as pd
import pytest
from sqlalchemy import Column, DateTime, ForeignKey, Integer, MetaData, String, Table
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from typer.testing import CliRunner

from metatables import (
    EncryptedString,
    PlatformManagedMetaTable,
    PlatformTimeIndexMetaTable,
    table_contract_from_sqlalchemy_model,
)
from metatables.cli.app import app
from metatables.models import encryption as module
from metatables.models.encryption import (
    EncryptionError,
    Keyring,
    column_context,
    decrypt_frame,
    decrypt_rows,
    decrypt_value,
    decrypt_values,
    encrypt_frame,
    encrypt_value,
    envelope_key_id,
    is_envelope,
    keyring_for_secret,
    set_keyring_source,
)

SECRET = "LEDGER_DATA_KEY"


@pytest.fixture
def keyrings():
    """Serve keyrings from memory, as the Secret would; cleared after the test."""
    rings = {SECRET: Keyring.new("2026-10")}

    def source(name):
        if name not in rings:
            raise EncryptionError(f"The Secret {name} does not exist.", code="secret_missing", secret=name)
        return rings[name].render()

    set_keyring_source(source)
    try:
        yield rings
    finally:
        set_keyring_source(None)


def test_envelope_round_trips_and_binds_to_its_column():
    ring = Keyring.new("k1")
    sealed = encrypt_value("hunter2", keyring=ring, context=column_context("ledger.account", "api_key"))
    assert is_envelope(sealed) and sealed.startswith("mt1.k1.") and "hunter2" not in sealed
    assert envelope_key_id(sealed) == "k1"
    assert decrypt_value(sealed, keyring=ring, context=column_context("ledger.account", "api_key")) == "hunter2"
    # Every write uses a fresh nonce, so equal values never look equal.
    assert sealed != encrypt_value("hunter2", keyring=ring, context=column_context("ledger.account", "api_key"))
    with pytest.raises(EncryptionError) as moved:
        decrypt_value(sealed, keyring=ring, context=column_context("ledger.account", "password"))
    assert moved.value.code == "invalid_envelope"
    tampered = sealed[:-4] + ("AAAA" if not sealed.endswith("AAAA") else "BBBB")
    with pytest.raises(EncryptionError):
        decrypt_value(tampered, keyring=ring, context=column_context("ledger.account", "api_key"))
    with pytest.raises(EncryptionError) as other:
        decrypt_value(sealed, keyring=Keyring.new("k2"), context=column_context("ledger.account", "api_key"))
    assert other.value.code == "unknown_key_id"
    with pytest.raises(EncryptionError) as text:
        encrypt_value(42, keyring=ring, context="t.c")
    assert text.value.code == "not_text"
    assert not is_envelope("plain") and not is_envelope(None) and not is_envelope("mt1.only")


def test_keyring_parses_rotates_and_refuses_malformed_values():
    ring = Keyring.new("2026-10")
    document = json.loads(ring.render())
    assert document["active"] == "2026-10" and set(document["keys"]) == {"2026-10"}
    parsed = Keyring.parse(ring.render(), secret=SECRET)
    assert parsed.keys == ring.keys and parsed.active == ring.active
    rotated = parsed.rotated("2026-11")
    assert rotated.active == "2026-11" and set(rotated.keys) == {"2026-10", "2026-11"}
    sealed = encrypt_value("x", keyring=parsed, context="t.c")
    assert decrypt_value(sealed, keyring=rotated, context="t.c") == "x"
    assert set(rotated.without("2026-10").keys) == {"2026-11"}
    with pytest.raises(EncryptionError):
        rotated.without("2026-11")
    with pytest.raises(EncryptionError):
        parsed.rotated("2026-10")
    for bad in ("not json", "{}", '{"active": "a", "keys": {}}', '{"active": "a", "keys": {"b": "AAAA"}}',
                '{"active": "a", "keys": {"a": "AAAA"}}', '{"active": "a", "keys": {"a": "***"}}'):
        with pytest.raises(EncryptionError) as captured:
            Keyring.parse(bad, secret=SECRET)
        assert captured.value.code == "invalid_keyring" and SECRET in str(captured.value)
        assert "AAAA" not in str(captured.value)


def test_keyrings_are_read_once_per_process_and_missing_secrets_fail_closed(keyrings):
    reads = []
    original = module._source

    def counting(name):
        reads.append(name)
        return original(name)

    set_keyring_source(counting)
    assert keyring_for_secret(SECRET).active == "2026-10"
    assert keyring_for_secret(SECRET).active == "2026-10"
    assert reads == [SECRET]
    with pytest.raises(EncryptionError) as missing:
        keyring_for_secret("OTHER")
    assert missing.value.code == "secret_missing"
    with pytest.raises(EncryptionError):
        keyring_for_secret("")


class Base(DeclarativeBase):
    metadata = MetaData()


class Account(PlatformManagedMetaTable, Base):
    __tablename__ = "account"
    __metatable_namespace__ = "ledger"
    __metatable_identifier__ = "ledger.account"
    uid: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(50))
    api_key: Mapped[str | None] = mapped_column(
        EncryptedString(secret=SECRET), info={"label": "API key", "description": "Broker key."}
    )


def test_model_contract_records_encryption_and_binds_the_type_to_its_column():
    contract = table_contract_from_sqlalchemy_model(Account)
    api_key = next(column for column in contract.columns if column.name == "api_key")
    assert api_key.data_type == "string" and api_key.backend_type == "TEXT"
    assert api_key.encryption.model_dump() == {"secret": SECRET}
    assert api_key.label == "API key"
    assert next(c for c in contract.columns if c.name == "name").encryption is None
    assert Account.__table__.c.api_key.type.context == "ledger.account.api_key"
    payload = contract.model_dump(mode="json")["columns"][2]
    assert payload["encryption"] == {"secret": SECRET}


def test_type_binds_to_its_column_without_the_platform_mixins():
    table = Table("plain_table", MetaData(), Column("id", Integer, primary_key=True),
                  Column("token", EncryptedString(secret=SECRET)))
    assert table.c.token.type.context == "plain_table.token"
    assert EncryptedString(secret=SECRET).context is None


def test_a_table_built_by_hand_is_bound_with_its_namespace_too():
    """``ledger.credential`` and ``sales.credential`` never share a binding (ADR 0042)."""
    ledger = Table("credential", MetaData(), Column("token", EncryptedString(secret="K")), schema="ledger")
    assert ledger.c.token.type.context == "ledger.credential.token"
    copied = ledger.to_metadata(MetaData(), schema="sales")
    assert copied.c.token.type.context == "sales.credential.token"


def test_type_encrypts_on_bind_and_decrypts_on_result_for_every_dialect(keyrings):
    column_type = Account.__table__.c.api_key.type
    for dialect in (postgresql.dialect(), sqlite.dialect()):
        sealed = column_type.process_bind_param("hunter2", dialect)
        assert is_envelope(sealed)
        assert column_type.process_result_value(sealed, dialect) == "hunter2"
        assert column_type.process_bind_param(sealed, dialect) == sealed  # already sealed
        assert column_type.process_bind_param(None, dialect) is None
        assert column_type.process_result_value("legacy plaintext", dialect) == "legacy plaintext"
    assert repr(column_type) == f"EncryptedString(secret={SECRET!r})"
    with pytest.raises(EncryptionError) as unbound:
        EncryptedString(secret=SECRET).process_bind_param("x", sqlite.dialect())
    assert unbound.value.code == "unbound_column"
    with pytest.raises(ValueError):
        EncryptedString(secret="  ")


def test_compiled_statements_carry_envelopes_on_every_dialect(keyrings):
    from metatables.compiled_sql.v1 import compile_sqlalchemy_statement

    physical = Account.__table__
    for dialect in ("postgresql", "sqlite", "mysql", "mssql"):
        operation = compile_sqlalchemy_statement(
            physical.insert().values(uid=1, name="a", api_key="hunter2"),
            operation="insert", data_source_uid="00000000-0000-0000-0000-000000000001", dialect=dialect,
        )
        parameters = operation.statement.parameters
        values = parameters if isinstance(parameters, list) else list(parameters.values())
        assert "hunter2" not in json.dumps(values)
        assert any(is_envelope(value) for value in values)


def test_values_of_an_in_list_leave_encrypted_on_every_dialect(keyrings):
    """IN values render as api_key_1_1, api_key_1_2, ...; each is sealed (MetaTables #100)."""
    from sqlalchemy import select

    from metatables.compiled_sql.v1 import compile_sqlalchemy_statement

    physical = Account.__table__
    statement = select(physical.c.uid).where(physical.c.api_key.in_(["hunter2", "swordfish"]))
    for dialect in ("postgresql", "sqlite", "mysql", "mssql"):
        operation = compile_sqlalchemy_statement(
            statement, operation="select", data_source_uid="00000000-0000-0000-0000-000000000001",
            dialect=dialect,
        )
        parameters = operation.statement.parameters
        values = parameters if isinstance(parameters, list) else list(parameters.values())
        assert len(values) == 2 and all(is_envelope(value) for value in values), (dialect, values)
        assert "hunter2" not in json.dumps(values) and "swordfish" not in json.dumps(values)


@pytest.mark.parametrize("definition, message", [
    ("Column(Integer, primary_key=True)", "primary key"),
    ("Column(unique=True)", "unique"),
    ("Column(ForeignKey('ledger__account.uid'))", "foreign key"),
])
def test_encrypted_columns_cannot_be_keys(definition, message):
    metadata = MetaData()
    Table("ledger__account", metadata, Column("uid", Integer, primary_key=True))
    kwargs = {}
    if "primary_key" in definition:
        kwargs["primary_key"] = True
    if "unique" in definition:
        kwargs["unique"] = True
    args = [ForeignKey("ledger__account.uid")] if "ForeignKey" in definition else []
    table = Table("t", metadata, Column("secret", EncryptedString(secret=SECRET), *args, **kwargs))
    with pytest.raises(ValueError, match=message):
        table_contract_from_sqlalchemy_model(table)


def test_encrypted_columns_cannot_be_the_time_index_or_grain():
    with pytest.raises(ValueError, match="grain"):
        class Reading(PlatformTimeIndexMetaTable, Base):
            __tablename__ = "ledger__reading_bad"
            __metatable_namespace__ = "ledger"
            __metatable_identifier__ = "ledger.reading_bad"
            __time_index_name__ = "time_index"
            __index_names__ = ["time_index", "token"]
            time_index: Mapped[DateTime] = mapped_column(DateTime(timezone=True), nullable=False)
            token: Mapped[str] = mapped_column(EncryptedString(secret=SECRET), nullable=False)


def _table(physical="ledger__account"):
    return {"physical_table_name": physical, "columns": [
        {"name": "uid", "data_type": "int64"},
        {"name": "api_key", "data_type": "string", "encryption": {"secret": SECRET}},
        {"name": "note", "data_type": "string", "encryption": None},
    ]}


def test_frames_and_rows_encrypt_before_upload_and_decrypt_after_read(keyrings):
    frame = pd.DataFrame({"uid": [1, 2, 3], "api_key": ["a", None, float("nan")], "note": ["n", "n", "n"]})
    sealed = encrypt_frame(frame, table=_table())
    assert frame["api_key"][0] == "a", "the caller's frame is untouched"
    assert is_envelope(sealed["api_key"][0]) and pd.isna(sealed["api_key"][1]) and pd.isna(sealed["api_key"][2])
    assert list(sealed["note"]) == ["n", "n", "n"]
    assert encrypt_frame(sealed, table=_table())["api_key"][0] == sealed["api_key"][0]
    opened = decrypt_frame(sealed.copy(), table=_table())
    assert list(opened["api_key"][:1]) == ["a"] and opened.attrs["undecrypted_columns"] == []
    rows = [{"uid": 1, "api_key": sealed["api_key"][0]}, {"uid": 2, "api_key": None}]
    assert decrypt_rows(rows, table=_table()) == [] and rows[0]["api_key"] == "a"
    assert decrypt_values([sealed["api_key"][0], None, "plain"], secret=SECRET,
                          table="ledger__account", column="api_key") == ["a", None, "plain"]
    with pytest.raises(EncryptionError, match="text only"):
        encrypt_frame(pd.DataFrame({"api_key": [1]}), table=_table())
    with pytest.raises(EncryptionError, match="physical name"):
        encrypt_frame(frame, table={"columns": _table()["columns"]})
    assert decrypt_frame(frame, table={"physical_table_name": "t", "columns": []}) is frame


def test_reads_without_the_secret_keep_envelopes_and_say_so(keyrings):
    sealed = encrypt_frame(pd.DataFrame({"uid": [1], "api_key": ["a"]}), table=_table())
    envelope = sealed["api_key"][0]
    set_keyring_source(lambda name: (_ for _ in ()).throw(
        EncryptionError("forbidden", code="secret_unavailable", secret=name)))
    opened = decrypt_frame(sealed.copy(), table=_table())
    assert opened["api_key"][0] == envelope and opened.attrs["undecrypted_columns"] == ["api_key"]
    rows = [{"uid": 1, "api_key": envelope}]
    assert decrypt_rows(rows, table=_table()) == ["api_key"] and rows[0]["api_key"] == envelope


def test_cli_prints_keyrings_and_rotates_them(tmp_path):
    runner = CliRunner()
    created = runner.invoke(app, ["encryption", "new-keyring", "--key-id", "2026-10"])
    assert created.exit_code == 0, created.output
    ring = Keyring.parse(created.output.strip())
    assert ring.active == "2026-10"
    path = tmp_path / "ring.json"
    path.write_text(created.output)
    rotated = runner.invoke(app, ["encryption", "rotate", "--from-file", str(path), "--key-id", "2026-11"])
    assert rotated.exit_code == 0, rotated.output
    new_ring = Keyring.parse(rotated.output.strip())
    assert new_ring.active == "2026-11" and new_ring.keys["2026-10"] == ring.keys["2026-10"]
    assert runner.invoke(app, ["encryption", "rotate"]).exit_code != 0


def test_authored_metadata_sends_encryption_changes_including_removal():
    from types import SimpleNamespace

    from metatables.migrations import _changed_authored_metadata

    current = SimpleNamespace(description="d", labels=[], table_contract={"columns": [
        {"name": "api_key", "encryption": {"secret": SECRET}}, {"name": "note"}]})
    unchanged = {"description": "d", "labels": [], "columns": [
        {"name": "api_key", "description": None, "encryption": {"secret": SECRET}},
        {"name": "note", "description": None, "encryption": None}]}
    assert _changed_authored_metadata(current, unchanged) == {}
    cleared = {"description": "d", "labels": [], "columns": [
        {"name": "api_key", "encryption": None}, {"name": "note", "encryption": {"secret": "OTHER"}}]}
    assert _changed_authored_metadata(current, cleared) == {"columns": [
        {"name": "api_key", "encryption": None}, {"name": "note", "encryption": {"secret": "OTHER"}}]}
