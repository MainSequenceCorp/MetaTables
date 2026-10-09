"""Each hosted pod logs the runtime database server's open connections once a minute.

Operators compare the count with ``max_connections`` to see whether T or the
number of pods can grow (issue 47). PostgreSQL and TimescaleDB only. The line
carries counts by session state and never a role, user or query.
"""

from __future__ import annotations

import asyncio
import logging
import re

from sqlalchemy import text
from sqlalchemy.pool import QueuePool

logger = logging.getLogger("metatables.connections")

INTERVAL_SECONDS = 60.0
# Counting sessions needs no privilege. The state of a session whose role the login
# may not inspect reads as NULL; background processes have no database.
COUNT = text(
    "SELECT coalesce(state, 'unknown'), count(*) FROM pg_stat_activity "
    "WHERE datid IS NOT NULL GROUP BY 1"
)


def count_connections(factory):
    """``({state: sessions}, max_connections)`` for a PostgreSQL catalog, else None."""
    with factory() as session:
        engine = session.get_bind()
        if engine.dialect.name != "postgresql":
            return None
        pool = engine.pool
        if isinstance(pool, QueuePool) and pool.checkedout() >= pool.size():
            return None  # every catalog connection is serving a request; count next time
        connection = session.connection()
        connection.execute(text("SET LOCAL statement_timeout = 1000"))
        counts = {state: int(sessions) for state, sessions in connection.execute(COUNT)}
        maximum = int(connection.execute(text("SHOW max_connections")).scalar())
    return counts, maximum


def connection_count_message(counts, maximum):
    states = " ".join(
        f"{re.sub(r'[^a-z]+', '_', state.lower()).strip('_')}={sessions}"
        for state, sessions in sorted(counts.items())
    )
    return f"database_connections total={sum(counts.values())} max_connections={maximum} {states}".rstrip()


def log_connection_count(catalog_factory):
    """Log one count. Never raises: a failed count only logs the error's type."""
    try:
        factory = catalog_factory()
        result = None if factory is None else count_connections(factory)
        if result is not None:
            logger.info(connection_count_message(*result))
    except Exception as exc:
        logger.info("database_connections unavailable: %s", type(exc).__name__)


async def log_connection_counts(catalog_factory, interval=INTERVAL_SECONDS):
    """Count every ``interval`` seconds on the loop's executor, never on a route thread."""
    while True:
        await asyncio.sleep(interval)
        await asyncio.to_thread(log_connection_count, catalog_factory)
