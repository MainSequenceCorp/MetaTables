"""Adapt SDK caller verification to FastAPI dependencies and HTTP errors."""

from functools import lru_cache

from fastapi import Depends, Header, HTTPException
from mainsequence.server.caller_assertions import (
    ASSERTION_HEADER,
    AuthenticatedCaller,
    CallerAssertionUnavailable,
    CallerAssertionVerifier,
    InvalidCallerAssertion,
)


@lru_cache(maxsize=1)
def configured_verifier() -> CallerAssertionVerifier:
    try:
        return CallerAssertionVerifier.from_environment()
    except CallerAssertionUnavailable as exc:
        raise HTTPException(
            status_code=503, detail="Caller authentication is unavailable."
        ) from exc


def authenticated_caller(
    assertion: str | None = Header(default=None, alias=ASSERTION_HEADER),
    verifier: CallerAssertionVerifier = Depends(configured_verifier),
) -> AuthenticatedCaller:
    """FastAPI dependency for caller-aware operations; never trust UID headers."""
    if assertion is None:
        raise HTTPException(status_code=401, detail="Caller assertion is required.")
    try:
        return verifier.verify(assertion)
    except InvalidCallerAssertion as exc:
        raise HTTPException(status_code=401, detail="Invalid caller assertion.") from exc
    except CallerAssertionUnavailable as exc:
        raise HTTPException(
            status_code=503, detail="Caller authentication is unavailable."
        ) from exc
