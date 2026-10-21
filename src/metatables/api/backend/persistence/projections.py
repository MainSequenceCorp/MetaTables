"""Materialize validated relational contracts in the independent catalog."""

from __future__ import annotations

import json
from collections import Counter
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from metatables.api.backend.contracts.table_contracts import ContractValidationError
from metatables.api.backend.persistence.models import (
    MetaTable,
    MetaTableColumn,
    MetaTableForeignKey,
    MetaTableIndex,
)

# Compare persisted scalar fields as well as fragments: either can be damaged
# independently. Row UUIDs and retrieval order are not contract state.
_PROJECTION_FIELDS = {
    "columns": (MetaTableColumn, "meta_table_uid", (
        "name", "logical_name", "data_type", "backend_type", "nullable",
        "primary_key", "unique", "ordinal_position", "description", "label",
    )),
    "indexes": (MetaTableIndex, "meta_table_uid", (
        "name", "columns", "unique", "method", "expression",
    )),
    "foreign_keys": (MetaTableForeignKey, "source_table_uid", (
        "name", "source_columns", "target_columns", "on_delete",
    )),
}


def load_contract_projections(session: Session, table_uids: list[UUID]) -> dict:
    """Read one batch under the caller's catalog lock; never cache across requests."""
    projections = {uid: {kind: [] for kind in _PROJECTION_FIELDS} for uid in table_uids}
    if not table_uids:
        return projections
    for kind, (model, owner, fields) in _PROJECTION_FIELDS.items():
        for row in session.scalars(select(model).where(getattr(model, owner).in_(table_uids))):
            values = {field: getattr(row, field) for field in fields}
            values["contract_fragment"] = row.contract_fragment
            if kind == "foreign_keys":
                values["target_table_uid"] = str(row.target_table_uid)
            projections[getattr(row, owner)][kind].append(values)
    return projections


def contract_projection_matches(projection: dict, contract: dict, targets: list[UUID]) -> bool:
    """Require exact projection contents, including duplicate/extra/missing rows."""
    def encode(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"))

    for kind, (_, _, fields) in _PROJECTION_FIELDS.items():
        expected = []
        for position, fragment in enumerate(contract[kind]):
            values = {field: fragment[field] for field in fields}
            values["contract_fragment"] = fragment
            if kind == "foreign_keys":
                values["target_table_uid"] = str(targets[position])
            expected.append(values)
        if Counter(map(encode, projection[kind])) != Counter(map(encode, expected)):
            return False
    return True


def same_contract_state(previous: dict, current: dict) -> bool:
    """Ignore reflection ordering of object lists, retaining order inside each object."""
    if not isinstance(previous, dict) or not isinstance(current, dict):
        return False

    def canonical(value):
        return {
            **value,
            **{key: sorted(value[key], key=lambda item: json.dumps(item, sort_keys=True))
               for key in ("columns", "indexes", "foreign_keys", "constraints")
               if isinstance(value.get(key), list)},
        }
    return canonical(previous) == canonical(current)


def _target_for_foreign_key(
    session: Session,
    *,
    source_data_source_uid: UUID,
    foreign_key: dict,
) -> MetaTable:
    value = foreign_key["target_meta_table_uid"]
    try:
        uid = UUID(value)
    except (TypeError, ValueError):
        uid = None
    target = session.get(MetaTable, uid) if uid is not None else None
    if (
        target is None
        or target.data_source_uid != source_data_source_uid
    ):
        raise ContractValidationError(
            f"Foreign key target MetaTable {value!r} was not found in the same data source.",
            code="foreign_key_target_not_found",
            field="table_contract.foreign_keys",
        )
    return target


def _check_target_columns(
    session: Session, *, foreign_key: dict, target: MetaTable, contract: dict | None = None,
    shapes: dict | None = None,
) -> None:
    if contract is None:
        shape = shapes.get(target.uid) if shapes is not None else None
        if shape is None:
            shape = (
                [{"name": row.name, "primary_key": row.primary_key, "unique": row.unique}
                 for row in session.scalars(
                    select(MetaTableColumn)
                    .where(MetaTableColumn.meta_table_uid == target.uid)
                    .order_by(MetaTableColumn.ordinal_position)
                )],
                [index.columns for index in session.scalars(select(MetaTableIndex).where(
                    MetaTableIndex.meta_table_uid == target.uid, MetaTableIndex.unique.__eq__(True)))],
            )
            if shapes is not None:
                shapes[target.uid] = shape
        columns, indexes = shape
    else:
        # A self-reference must validate against its freshly observed contract,
        # not a damaged projection that this finalization is about to repair.
        columns = sorted(contract["columns"], key=lambda column: column["ordinal_position"])
        indexes = [index["columns"] for index in contract["indexes"] if index["unique"]]
    target_names = {column["name"] for column in columns}
    wanted = foreign_key["target_columns"]
    missing = [name for name in wanted if name not in target_names]
    if missing:
        raise ContractValidationError(
            f"Foreign key references target columns absent from the target MetaTable: {missing}.",
            code="foreign_key_target_column_not_found",
            field="table_contract.foreign_keys",
        )
    single_unique = len(wanted) == 1 and any(
        column["name"] == wanted[0] and (column["primary_key"] or column["unique"]) for column in columns
    )
    primary_key_names = [column["name"] for column in columns if column["primary_key"]]
    primary_key_set = bool(primary_key_names) and primary_key_names == wanted
    unique_index = any(list(index or []) == wanted for index in indexes)
    if not (single_unique or primary_key_set or unique_index):
        raise ContractValidationError(
            "Foreign key target_columns must reference a primary-key or unique MetaTable column set.",
            code="foreign_key_target_columns_not_unique",
            field="table_contract.foreign_keys",
        )


def resolved_foreign_key_targets(
    session: Session,
    *,
    data_source_uid: UUID,
    contract: dict,
    source_table_uid: UUID | None = None,
    shapes: dict | None = None,
) -> list[UUID]:
    """Preflight all targets before registering the new source table.

    ``shapes`` keeps each target's key columns across calls of one request; the
    caller clears it when it replaces a projection.
    """
    targets = []
    for foreign_key in contract["foreign_keys"]:
        target = _target_for_foreign_key(
            session,
            source_data_source_uid=data_source_uid,
            foreign_key=foreign_key,
        )
        _check_target_columns(session, foreign_key=foreign_key, target=target,
                              contract=contract if target.uid == source_table_uid else None,
                              shapes=shapes)
        targets.append(target.uid)
    return targets


def materialize_contract_projection(
    session: Session, *, table: MetaTable, contract: dict, foreign_key_targets: list[UUID] | None
) -> None:
    """Insert projections with the table in its caller-owned transaction."""
    for column in contract["columns"]:
        session.add(
            MetaTableColumn(
                meta_table_uid=table.uid,
                name=column["name"],
                logical_name=column["logical_name"],
                data_type=column["data_type"],
                backend_type=column["backend_type"],
                nullable=column["nullable"],
                primary_key=column["primary_key"],
                unique=column["unique"],
                ordinal_position=column["ordinal_position"],
                description=column["description"],
                label=column["label"],
                contract_fragment=column,
            )
        )
    for index in contract["indexes"]:
        session.add(
            MetaTableIndex(
                meta_table_uid=table.uid,
                name=index["name"],
                columns=index["columns"],
                unique=index["unique"],
                method=index["method"],
                expression=index["expression"],
                contract_fragment=index,
            )
        )
    # A replacement must expose its new keys inside this transaction before
    # validating references to itself, including newly reflected composite keys.
    session.flush()
    if foreign_key_targets is None:
        foreign_key_targets = resolved_foreign_key_targets(
            session, data_source_uid=table.data_source_uid, contract=contract
        )
    for foreign_key, target_uid in zip(contract["foreign_keys"], foreign_key_targets, strict=True):
        session.add(
            MetaTableForeignKey(
                source_table_uid=table.uid,
                target_table_uid=target_uid,
                name=foreign_key["name"],
                source_columns=foreign_key["source_columns"],
                target_columns=foreign_key["target_columns"],
                on_delete=foreign_key["on_delete"],
                contract_fragment=foreign_key,
            )
        )
    session.flush()
