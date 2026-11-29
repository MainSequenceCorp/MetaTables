"""A run reports its end when the platform stops its process (MetaTables #175).

The platform stops a Job run with SIGTERM and kills it 30 seconds later: a cancel,
the Job's maximum runtime and a node eviction all go this way. Python's default
answer to SIGTERM is to exit at once and run no ``finally``, so the run would never
report its end and its update would stay held for every later run.
"""

from __future__ import annotations

import signal
import threading
from contextlib import contextmanager

_handling = False


@contextmanager
def report_end_when_stopped():
    """For the time of a run, make SIGTERM raise ``SystemExit`` in the main thread.

    ``SystemExit`` unwinds the run through its ``finally`` blocks, which end the
    started update as failed and close the invocation, and no further node starts.
    The value is true once the stop arrived.

    Nothing changes in a thread other than the main one, where Python delivers no
    signal, inside a run that already handles it, or for an application that ignores
    SIGTERM. A handler the application installed is put back when the run ends and
    is then called, so the application still sees the signal.
    """
    global _handling
    stopped: list[int] = []
    if _handling or threading.current_thread() is not threading.main_thread():
        yield stopped
        return
    previous = signal.getsignal(signal.SIGTERM)
    # ``None`` is a handler that was not installed from Python: it cannot be put back.
    if previous is None or previous == signal.SIG_IGN:
        yield stopped
        return

    def stop(signum, _frame):
        # A second signal must not interrupt the end the first one is reporting.
        if not stopped:
            stopped.append(signum)
            raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, stop)
    _handling = True
    try:
        yield stopped
    finally:
        _handling = False
        signal.signal(signal.SIGTERM, previous)
        if stopped and callable(previous):
            previous(stopped[0], None)
