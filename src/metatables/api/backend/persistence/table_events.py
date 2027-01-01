"""Tell listeners which tables' metadata a committed catalog transaction changed, and
which migration provider was deployed.

Every catalog session collects the tables whose row or columns a flush touched and
hands their uids to the listeners after the commit. A listener runs on the
committing thread, so it must only take note and return.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from itertools import chain
from uuid import UUID

from sqlalchemy import event
from sqlalchemy.orm import Session

from metatables.api.backend.persistence.models import MetaTable, MetaTableColumn

logger = logging.getLogger(__name__)

_CHANGED = "changed_tables"
_listeners: list[Callable[[frozenset[UUID]], None]] = []
_deployment_listeners: list[Callable[[str], None]] = []


def subscribe(listener: Callable[[frozenset[UUID]], None]) -> None:
    """Call ``listener`` with the uids of changed tables after each commit."""
    if listener not in _listeners:
        _listeners.append(listener)


def unsubscribe(listener: Callable[[frozenset[UUID]], None]) -> None:
    if listener in _listeners:
        _listeners.remove(listener)


def subscribe_deployments(listener: Callable[[str], None]) -> None:
    """Call ``listener`` with a provider's key each time its migration was finalized."""
    if listener not in _deployment_listeners:
        _deployment_listeners.append(listener)


def unsubscribe_deployments(listener: Callable[[str], None]) -> None:
    if listener in _deployment_listeners:
        _deployment_listeners.remove(listener)


def announce_deployment(provider_key: str) -> None:
    """Say that ``provider_key``'s finalization committed, whether or not it changed a table."""
    for listener in list(_deployment_listeners):
        try:
            listener(provider_key)
        except Exception:  # a listener never fails the request that committed
            logger.exception("deployment listener failed")


def _collect(session: Session, _context) -> None:
    if not _listeners:
        return
    changed = session.info.setdefault(_CHANGED, set())
    for item in chain(session.new, session.dirty):
        if isinstance(item, MetaTable):
            changed.add(item.uid)
        elif isinstance(item, MetaTableColumn):
            changed.add(item.meta_table_uid)


def _after_commit(session: Session) -> None:
    changed = frozenset(uid for uid in session.info.pop(_CHANGED, ()) if uid is not None)
    if not changed:
        return
    for listener in list(_listeners):
        try:
            listener(changed)
        except Exception:  # a listener never fails the request that committed
            logger.exception("table change listener failed")


def _forget(session: Session, *_args) -> None:
    session.info.pop(_CHANGED, None)


event.listen(Session, "after_flush", _collect)
event.listen(Session, "after_commit", _after_commit)
event.listen(Session, "after_rollback", _forget)
