"""The full security check, recorded on the security state (ADR 0023).

The daily check Job runs it, and so does the Admin's "Run security check now":
Hosted starts that Job, Local runs the check in the request. It never pauses
caller SQL; a failed check rolls back what it changed and is recorded.
"""

import logging
from datetime import UTC, datetime

from sqlalchemy import select

from metatables.api.backend.persistence.models import SQLPrincipal, SQLSecurityState

logger = logging.getLogger(__name__)
# Failed platform reads in a row after which the check stops asking about callers.
FAILED_READS = 3


def _now():
    return datetime.now(UTC).isoformat()


def _record(session, record):
    """Write the last check in a short transaction of its own."""
    state = session.get(SQLSecurityState, 1, with_for_update=True, populate_existing=True)
    if state is not None:
        state.last_check = record
    session.commit()


def _forget_deleted_callers(session, access, deleted):
    """Forget the stored callers that ``deleted`` says no longer exist (#204).

    The platform is asked before any lock is taken. A caller whose read fails stays, and
    several failures in a row end the questions; the next check asks again. The rows go
    with the check's transaction, so a failed check forgets nobody.
    """
    stored = sorted(session.scalars(select(SQLPrincipal.user_uid)), key=str)
    session.commit()
    gone, answered, failures = [], 0, 0
    for uid in stored:
        try:
            if deleted(uid):
                gone.append(uid)
            answered, failures = answered + 1, 0
        except Exception:
            logger.warning("Looking up stored caller %s failed", uid, exc_info=True)
            failures += 1
            if failures == FAILED_READS:
                break
    if gone:
        access.forget_callers(session, gone)
    return {"stored": len(stored) - len(gone), "forgotten": [str(uid) for uid in gone], "unchecked": len(stored) - answered}


def _drop_retired_roles(session, access):
    """Drop the roles nobody has any more. The check has already taken everything they held,
    so a failure here never fails it: the next check tries again."""
    try:
        dropped, kept = access.drop_retired_roles(session)
    except Exception as exc:
        session.rollback()
        logger.warning("Dropping retired database roles failed", exc_info=True)
        return {"dropped": 0, "kept": [], "error": getattr(exc, "code", None) or type(exc).__name__}
    if kept:
        logger.warning("Retired database roles that are still in use: %s", ", ".join(kept))
    return {"dropped": len(dropped), "kept": kept}


def run_security_check(session, access, *, trigger, revisions=None, namespace_owners=None, caller_deleted=None):
    """Run the full check in ``session`` and record its outcome.

    ``trigger`` is ``schedule`` or ``admin``. ``namespace_owners``, given by the hosted
    Job, reports which namespaces have no owning branch and why (#182); it changes
    nothing. ``caller_deleted``, also given by the hosted Job, asks the platform whether a
    User was deleted: the check then forgets that caller, and drops the database roles
    that left the plan (#204). Returns the record; a failure is recorded with its error
    code and raised again.
    """
    session.info["sql_security_maintenance"] = True
    started = _now()
    _record(session, dict(trigger=trigger, outcome="running", started_at=started))
    callers = None
    try:
        if caller_deleted is not None:
            callers = _forget_deleted_callers(session, access, caller_deleted)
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
    if callers is not None:
        roles = _drop_retired_roles(session, access)
        record = record | {"callers": callers, "retired_roles": roles}
        if roles["dropped"]:
            record["outcome"] = "repaired"
        _record(session, record)
    logger.info("Security check (%s): %s, %s statements", trigger, record["outcome"], statements)
    return record
