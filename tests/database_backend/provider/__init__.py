"""Portable application provider exercised through the client Alembic environment."""

import sqlalchemy as sa
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from metatables import PlatformManagedMetaTable, sqlalchemy_naming_convention
from metatables.migrations import AlembicMetaTableMigration, build_alembic_version_metatable


class Base(DeclarativeBase):
    metadata = sa.MetaData(naming_convention=sqlalchemy_naming_convention())


class Measurement(PlatformManagedMetaTable, Base):
    __tablename__ = "contract_measurement"
    __metatable_namespace__ = "contract_provider"
    __metatable_identifier__ = "contract_provider.measurement"
    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=False)
    value: Mapped[str] = mapped_column(sa.String(32))


Version = build_alembic_version_metatable(
    class_name="ContractVersion",
    namespace="contract_provider",
    identifier="contract_provider.version",
    schema=None,
    table_name="contract_provider_version",
)
migration = AlembicMetaTableMigration(
    package="tests.database_backend.provider",
    migration_namespace="contract_provider",
    script_location="tests.database_backend.provider:",
    target_metadata=Base.metadata,
    alembic_registry=Version,
    metatable_models=[Measurement],
    supported_dialects=("sqlite", "postgresql", "mysql", "mssql"),
)
