"""The platform trace of the request being handled (ADR 0034)."""

import re

from opentelemetry import trace

TRACE_ID = re.compile(r"[0-9a-f]{32}")


def current_trace_id() -> str | None:
    """The W3C trace id of the current request, or ``None`` outside a trace.

    On the platform it is the trace of the request's own span, which continues the
    caller's trace; a local API without one has none.
    """
    span = trace.get_current_span().get_span_context()
    return format(span.trace_id, "032x") if span.is_valid else None
