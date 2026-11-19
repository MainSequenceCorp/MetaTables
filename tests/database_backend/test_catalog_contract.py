"""Identical system-schema contract for every advertised database backend."""

import sqlalchemy as sa
from alembic.script import ScriptDirectory

from metatables.api.backend.persistence.database import migration_config, upgrade_catalog
from metatables.api.backend.persistence.models import Base


def test_explicit_bootstrap_creates_complete_catalog(engine):
    assert not sa.inspect(engine).get_table_names()
    upgrade_catalog(engine)
    inspector = sa.inspect(engine)
    assert set(Base.metadata.tables) <= set(inspector.get_table_names())
    for table in Base.metadata.sorted_tables:
        assert set(table.columns.keys()) == {c["name"] for c in inspector.get_columns(table.name)}
    upgrade_catalog(engine)
    with engine.connect() as connection:
        # The heads this package ships; a new revision changes them, not this test.
        assert [connection.scalar(sa.text("SELECT version_num FROM metatables_catalog_version"))] == sorted(
            ScriptDirectory.from_config(migration_config()).get_heads())


def test_runtime_uniqueness_null_identifiers_and_catalog_cascade(engine):
    from uuid import uuid4

    import pytest
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import Session

    from metatables.api.backend.persistence.models import (
        DataSource,
        MetaTable,
        MetaTableGrant,
        MetaTableNamespace,
        Namespace,
    )

    upgrade_catalog(engine)
    user, source_uid = uuid4(), uuid4()
    with Session(engine) as session:
        session.add_all(
            [
                DataSource(
                    uid=source_uid,
                    created_by_user_uid=user,
                    display_name="Runtime",
                    class_type="postgresql",
                    configuration={},
                    is_default=True,
                    is_runtime=True,
                ),
                DataSource(
                    created_by_user_uid=user,
                    display_name="Candidate",
                    class_type="postgresql",
                    configuration={},
                ),
                DataSource(
                    created_by_user_uid=user,
                    display_name="Another candidate",
                    class_type="postgresql",
                    configuration={},
                ),
            ]
        )
        session.commit()
        session.add(
            DataSource(
                created_by_user_uid=user,
                display_name="Conflicting runtime",
                class_type="postgresql",
                configuration={},
                is_default=True,
                is_runtime=True,
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()
        namespace = Namespace(name="testing")
        session.add(namespace)
        session.flush()
        rows = [
            MetaTable(
                kind="relational",
                data_source_uid=source_uid,
                physical_schema="public",
                physical_table_name=f"t_{i}",
                management_mode="external_registered",
                schema_management_mode="external_registered",
                provisioning_status="active",
            )
            for i in range(2)
        ]
        session.add_all(rows)
        session.flush()
        session.add_all(MetaTableNamespace(meta_table_uid=row.uid, namespace_uid=namespace.uid) for row in rows)
        session.flush()
        session.add(
            MetaTableGrant(
                meta_table_uid=rows[0].uid,
                principal_kind="user",
                principal_uid=user,
                access_level="owner",
            )
        )
        session.commit()
        session.delete(namespace)
        session.commit()
        assert session.get(MetaTable, rows[0].uid) is not None
        assert session.query(MetaTableNamespace).count() == 0
        uid = rows[0].uid
        session.delete(rows[0])
        session.commit()
        assert (
            session.scalar(
                sa.select(sa.func.count())
                .select_from(MetaTableGrant)
                .where(MetaTableGrant.meta_table_uid == uid)
            )
            == 0
        )
        assert session.get(MetaTable, rows[1].uid) is not None


def test_optional_constraint_names_are_null_distinct(engine):
    from uuid import uuid4

    from sqlalchemy.orm import Session

    from metatables.api.backend.persistence.models import MetaTable, MetaTableIndex

    upgrade_catalog(engine)
    with Session(engine) as session:
        table = MetaTable(
            kind="relational",
            data_source_uid=uuid4(),
            physical_schema="public",
            physical_table_name="example",
            management_mode="external_registered",
            schema_management_mode="external_registered",
            provisioning_status="active",
        )
        session.add(table)
        session.flush()
        session.add_all(
            [
                MetaTableIndex(meta_table_uid=table.uid, columns=["a"], unique=False),
                MetaTableIndex(meta_table_uid=table.uid, columns=["b"], unique=False),
            ]
        )
        session.commit()


def test_populated_upgrade_preserves_every_audit_record(engine, backend):
    from datetime import datetime, timezone
    from uuid import uuid4

    from alembic import command
    from sqlalchemy.orm import Session

    from metatables.api.backend.persistence.database import (
        catalog_migration_connection,
        migration_config,
    )
    from metatables.api.backend.persistence.models import GrantAudit, MetaTable

    config = migration_config()
    with catalog_migration_connection(engine) as connection:
        config.attributes["connection"] = connection
        backend.catalog.initialize_namespace(connection)
        command.upgrade(config, "0001_initial")
    uid = uuid4()
    with Session(engine) as session:
        # A Core insert names only the columns of the revision under test.
        session.execute(
            sa.insert(MetaTable).values(
                uid=uid,
                kind="relational",
                data_source_uid=uuid4(),
                physical_schema="public",
                physical_table_name="preserved",
                management_mode="external_registered",
                schema_management_mode="external_registered",
                provisioning_status="active",
            )
        )
        session.commit()
    principals = [uuid4(), uuid4()]
    legacy = sa.Table("meta_table_inherited_grant", sa.MetaData(), autoload_with=engine)
    for name in ("uid", "meta_table_uid", "source_namespace_uid", "principal_uid"):
        legacy.c[name].type = sa.Uuid()
    with engine.begin() as connection:
        for principal in principals:
            connection.execute(
                legacy.insert().values(
                    uid=uuid4(),
                    meta_table_uid=uid,
                    source_namespace_uid=uuid4(),
                    principal_kind="user",
                    principal_uid=principal,
                    can_view=True,
                    can_edit=False,
                    created_at=datetime.now(timezone.utc),
                )
            )
    upgrade_catalog(engine)
    with Session(engine) as session:
        assert session.get(MetaTable, uid).physical_table_name == "preserved"
        assert set(session.scalars(sa.select(GrantAudit.principal_uid))) == set(principals)
