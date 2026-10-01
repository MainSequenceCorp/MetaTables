"""Apply catalog referential actions in the caller's unit of work.

SQL Server rejects multiple cascade paths. Keeping the logical actions here for
all engines preserves the same deletion behavior while retaining every FK check.
No application table or external table is touched by this catalog-only walk.
"""
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.orm import Session


def cascade_catalog_delete(connection, table, condition, ancestors=()):
    if table.name in ancestors:
        raise RuntimeError('Cyclic catalog cascade')
    for child in table.metadata.tables.values():
        for constraint in child.foreign_key_constraints:
            if constraint.referred_table is not table or not constraint.ondelete:
                continue
            if len(constraint.elements) != 1:
                raise RuntimeError('Composite catalog cascade requires an explicit implementation')
            foreign_key = constraint.elements[0]
            selected = sa.select(foreign_key.column).where(condition).distinct().subquery()
            affected = foreign_key.parent.in_(sa.select(*selected.c))
            action = constraint.ondelete.upper()
            if action == 'SET NULL':
                connection.execute(child.update().where(affected).values({foreign_key.parent.name: None}))
            elif action == 'CASCADE':
                cascade_catalog_delete(connection, child, affected, (*ancestors, table.name))
                connection.execute(child.delete().where(affected))


@event.listens_for(Session, 'before_flush')
def apply_catalog_actions(session, flush_context, instances):
    from metatables.api.backend.persistence.models import Base
    for row in list(session.deleted):
        if not isinstance(row, Base):
            continue
        mapper = sa.inspect(type(row))
        condition = sa.and_(*(column == getattr(row, column.name) for column in mapper.primary_key))
        cascade_catalog_delete(session.connection(), mapper.local_table, condition)
