"""How Auto Ontology's migrations run here: in its schema of MetaTables' database (ADR 0038).

This file is MetaTables' own. Auto Ontology's expects a database to itself: it points the login
it runs as, which would be a shared one, at the schema ``public``.
"""

from alembic import context
from auto_ontology.dal.schema import METADATA
from auto_ontology.dal.session import get_engine
from sqlalchemy import event

engine = get_engine()


@event.listens_for(engine, "before_cursor_execute", retval=True)
def without_trigrams(connection, cursor, statement, parameters, execution, many):
    """Skip the extension pg_trgm and its indexes. They only make names faster to find, and an
    extension would be for the whole database, not for this schema."""
    return ("SELECT 1" if "trgm" in statement else statement), parameters


with engine.connect() as connection:
    # The migrations name constraints by the rule in METADATA.
    context.configure(connection=connection, target_metadata=METADATA, version_table="alembic_version")
    with context.begin_transaction():
        context.run_migrations()
engine.dispose()
