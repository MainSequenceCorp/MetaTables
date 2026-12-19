"""The full security check, recorded on the security state (ADR 0023).

The daily check Job runs it, and so does the Admin's "Run security check now":
Hosted starts that Job, Local runs the check in the request. It never pauses
caller SQL; a failed check rolls back what it changed and is recorded.
"""

import logging
from datetime import UTC, datetime

from metatables.api.backend.persistence.models import SQLSecurityState

logger = logging.getLogger(__name__)

# The record's report of Team bindings whose Team has a workload User member (#182).
TEAM_WORKLOADS = "team_workloads"
TEAM_MEMBERS_NOT_READ = {"status": "not_read", "reason": (
    "This run did not read Team members. They are read only when an admin runs the check "
    "from the Admin.")}


def _now():
    return datetime.now(UTC).isoformat()


def _with_team_workloads(record, previous):
    """``record`` with the Team report: an admin's run keeps the one its request read; a
    scheduled run reads no Team members and says so."""
    report = (previous or {}).get(TEAM_WORKLOADS) if record["trigger"] == "admin" else None
    return {**record, TEAM_WORKLOADS: report or TEAM_MEMBERS_NOT_READ}


def _record(session, record):
    """Write the last check in a short transaction of its own."""
    state = session.get(SQLSecurityState, 1, with_for_update=True, populate_existing=True)
    if state is not None:
        state.last_check = _with_team_workloads(record, state.last_check)
    session.commit()


def record_team_workloads(session, report):
    """Keep the Team report an admin's request read on the last check, for the run it starts.
    It changes no binding."""
    state = session.get(SQLSecurityState, 1, with_for_update=True, populate_existing=True)
    if state is not None:
        state.last_check = {**(state.last_check or {}), TEAM_WORKLOADS: report}
    session.commit()


def run_security_check(session, access, *, trigger, revisions=None):
    """Run the full check in ``session`` and record its outcome.

    ``trigger`` is ``schedule`` or ``admin``. Returns the record; a failure is
    recorded with its error code and raised again.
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
    state = session.get(SQLSecurityState, 1)
    record = _with_team_workloads(dict(trigger=trigger, outcome="repaired" if statements else "passed",
                                       started_at=started, finished_at=_now(), statements=statements),
                                  state.last_check)
    state.last_check = record
    session.commit()
    logger.info("Security check (%s): %s, %s statements", trigger, record["outcome"], statements)
    return record
