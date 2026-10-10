"""Named bootstrap timings without connection material or exception text."""

import logging
from contextlib import contextmanager
from time import perf_counter

logger = logging.getLogger("metatables.bootstrap")


@contextmanager
def bootstrap_phase(name):
    started = perf_counter()
    status = "failed"
    try:
        yield
        status = "complete"
    finally:
        logger.info("Bootstrap phase %s took %.3fs (status %s)",
                    name, perf_counter() - started, status)
