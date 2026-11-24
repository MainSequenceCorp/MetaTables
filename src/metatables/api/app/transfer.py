"""Admission and byte limits applied before FastAPI parses bulk JSON."""

import asyncio
import logging
import time
from contextlib import suppress

from starlette.responses import JSONResponse

from metatables.api.request_timing import log_fields, milliseconds
from metatables.contracts.transfer import (
    DEFAULT_LIMITS,
    OperationCancellation,
    operation_cancellation,
    operation_deadline,
)

DATA_ACTIONS = frozenset({
    "run-query", "execute-operation", "execute-transaction", "read", "get-data-between-dates-from-remote",
    "get-data-between-dates-from-table-update", "get-last-observation",
    "insert-data-into-table", "delete-after-date", "set-last-update-index-time", "reconcile",
})


class TransferMiddleware:
    def __init__(self, app, limits=DEFAULT_LIMITS):
        self.app, self.limits = app, limits
        # Data requests share the process's T (ADR 0022). The stack is built before
        # the runtime configures T, so the slots are sized on first use.
        self.slots = None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"].rstrip("/").split("/")[-1] not in DATA_ACTIONS:
            return await self.app(scope, receive, send)
        if self.slots is None:
            from metatables.api.backend.backends.connection_pool import concurrency
            self.slots = asyncio.Semaphore(concurrency())

        async def reject(status, code, headers=None):
            await JSONResponse({"detail": {"code": code}}, status_code=status,
                               headers=headers)(scope, receive, send)

        started = time.monotonic()
        request_bytes = response_bytes = 0
        try:
            await asyncio.wait_for(self.slots.acquire(), timeout=self.limits.queue_seconds)
        except TimeoutError:
            log_fields(scope)["admission_wait_ms"] = milliseconds(time.monotonic() - started)
            return await reject(429, "transfer_capacity_exceeded", {"Retry-After": "1"})
        token = operation_deadline.set(started + self.limits.deadline_seconds)
        admitted = time.monotonic()
        # The platform's request log carries the wait (issue 47).
        log_fields(scope)["admission_wait_ms"] = milliseconds(admitted - started)
        cancellation = OperationCancellation()
        cancel_token = operation_cancellation.set(cancellation)
        monitor = None
        try:
            body = bytearray()
            while True:
                try:
                    message = await asyncio.wait_for(receive(), timeout=max(
                        .001, operation_deadline.get() - time.monotonic()))
                except TimeoutError:
                    return await reject(408, "transfer_deadline_exceeded")
                if message["type"] == "http.disconnect":
                    return
                part = message.get("body", b"")
                request_bytes += len(part)
                if len(body) + len(part) > self.limits.max_request_bytes:
                    return await reject(413, "transfer_request_too_large")
                body.extend(part)
                if not message.get("more_body", False):
                    break
            delivered = False
            disconnected = asyncio.Event()
            async def watch_disconnect():
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        disconnected.set()
                        await asyncio.to_thread(cancellation.cancel)
                        return
            monitor = asyncio.create_task(watch_disconnect())

            async def bounded_receive():
                nonlocal delivered, body
                if delivered:
                    await disconnected.wait()
                    return {"type": "http.disconnect"}
                delivered = True
                result = bytes(body)
                body = None
                return {"type": "http.request", "body": result, "more_body": False}

            # Routes construct bounded pages; this is an envelope safety check.
            start = None
            response = bytearray()

            async def bounded_send(message):
                nonlocal start, response_bytes
                if message["type"] == "http.response.start":
                    start = message
                elif message["type"] == "http.response.body":
                    response_bytes += len(message.get("body", b""))
                    response.extend(message.get("body", b""))
                    if len(response) > self.limits.max_response_bytes:
                        raise ResponseTooLarge()
                    if not message.get("more_body", False):
                        await send(start)
                        await send({"type": "http.response.body", "body": bytes(response)})

            try:
                await self.app(scope, bounded_receive, bounded_send)
            except ResponseTooLarge:
                await reject(413, "transfer_response_too_large")
        finally:
            logging.getLogger("metatables.client.transfer").info("transfer_completed", extra={
                "duration_seconds": time.monotonic() - started,
                "queue_seconds": admitted - started, "request_bytes": request_bytes,
                "response_bytes": response_bytes,
                "action": scope["path"].rstrip("/").split("/")[-1],
            })
            if monitor is not None:
                monitor.cancel()
                with suppress(asyncio.CancelledError):
                    await monitor
            operation_cancellation.reset(cancel_token)
            operation_deadline.reset(token)
            self.slots.release()


class ResponseTooLarge(Exception):
    pass
