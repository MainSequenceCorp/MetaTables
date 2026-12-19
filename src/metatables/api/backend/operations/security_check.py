"""The full security check, recorded on the security state (ADR 0023).

The daily check Job runs it, and so does the Admin's "Run security check now":
Hosted starts that Job, Local runs the check in the request. It never pauses
caller SQL; a failed check rolls back what it changed and is recorded.
"""

import logging
from datetime import UTC, datetime

from metatables.api.backend.persistence.models import SQLSecurityState

logger = logging.getLogger(__name__)


def _now():
    return datetime.now(UTC).isoformat()


def _record(session, record):
    """Write the last check in a short transaction of its own."""
    state = session.get(SQLSecurityState, 1, with_for_update=True, populate_existing=True)
    if state is not None:
        state.last_check = record
    session.commit()


def run_security_check(session, access, *, trigger, revisions=None, namespace_owners=None):
    """Run the full check in ``session`` and record its outcome.

    ``trigger`` is ``schedule`` or ``admin``. ``namespace_owners``, given by the hosted
    Job, reports which namespaces have no owning branch and why (#182); it changes
    nothing. Returns the record; a failure is recorded with its error code and raised
    again.
    """
    session.info["sql_security_maintenance"] = True
    started = _now()
    _record(session, dict(trigger=trigger, outcome="running", started_at=started))
    try:
        statements = access.check(session, revisions=revisions) or 0
    except Exception as exc:
        session.rollback()
        error = getattr(exc, "code", None) or type(exc).__name__
        _record(session, dict(trigger=trigger, outcome="failed", started_at=started, finished_at=_now(),
                              error=error))
        logger.warning("Security check (%s) failed: %s", trigger, error)
        raise
    record = dict(trigger=trigger, outcome="repaired" if statements else "passed", started_at=started,
                  finished_at=_now(), statements=statements)
    if namespace_owners is not None:
        record["namespace_owners"] = namespace_owners(session)
    session.get(SQLSecurityState, 1).last_check = record
    session.commit()
    logger.info("Security check (%s): %s, %s statements", trigger, record["outcome"], statements)
    return record
