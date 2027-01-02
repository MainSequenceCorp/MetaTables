"""Server-side error logs: every failure the API translates keeps its traceback."""

import logging

from metatables.contracts.log import redact_text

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


MAX_LOGGED_DETAIL = 1000


def response_summary(error: BaseException) -> str:
    """The code and detail the client received, so the log line alone names the cause.

    A refused compiled SQL statement otherwise logs only ``400 HTTPException`` where
    the traceback is not shown (MetaTables #111).
    """
    code, detail = getattr(error, "code", None), getattr(error, "detail", None)
    facts = []
    if isinstance(detail, dict):
        # Where and why a time-index write failed; never a constraint's refused value (#201).
        facts = [f"{name}={detail[name]}" for name in ("step", "cause", "database_code") if detail.get(name)]
        code, detail = detail.get("code", code), detail.get("detail")
    parts = [str(code)] if code else []
    if facts:
        parts.append(" ".join(facts))
    if detail is not None and detail != "" and detail != code:
        parts.append(str(detail))
    return redact_text(": ".join(parts))[:MAX_LOGGED_DETAIL]


def log_translated(request, error: BaseException, status_code: int) -> None:
    """Log server failures and any exception translated into a client response."""
    if status_code < 500 and translated_cause(error) is None:
        return
    summary = response_summary(error)
    logger.log(
        logging.ERROR if status_code >= 500 else logging.WARNING,
        "%s %s -> %s %s%s", request.method, request.url.path, status_code, type(error).__name__,
        f" {summary}" if summary else "",
        exc_info=error,
    )
