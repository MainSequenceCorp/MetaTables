"""Server-side error logs: every failure the API translates keeps its traceback."""

import logging

from metatables.log_contract import redact_text

logger = logging.getLogger("metatables.api")


class RedactingFormatter(logging.Formatter):
    """Mask credential patterns in the message and the rendered traceback."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_text(super().format(record))


def configure_logging() -> None:
    """Emit ``metatables.*`` warnings and errors when the host configured no handler."""
    package = logging.getLogger("metatables")
    if package.hasHandlers():
        return
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    package.addHandler(handler)


def translated_cause(error: BaseException) -> BaseException | None:
    if error.__cause__ is not None:
        return error.__cause__
    return None if error.__suppress_context__ else error.__context__


def log_translated(request, error: BaseException, status_code: int) -> None:
    """Log server failures and any exception translated into a client response."""
    if status_code < 500 and translated_cause(error) is None:
        return
    logger.log(
        logging.ERROR if status_code >= 500 else logging.WARNING,
        "%s %s -> %s %s", request.method, request.url.path, status_code, type(error).__name__,
        exc_info=error,
    )
