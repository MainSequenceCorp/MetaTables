---
name: metatables-hosted-requests
description: "Build or review Python applications, APIs, Jobs and libraries that call hosted MetaTables. Use for automatic wake from scale to zero, request deadlines, cold starts, timeout responses, retries and removing readiness polling. Local SQLite setup belongs to metatables-local-development."
---

# Calling hosted MetaTables

## Send the operation once

Call the public `metatables` method that does the work. If the application
already has a table, call `table.read_rows(...)` directly. Use the same
pattern for catalog lookups, queries, uploads and updates. Leave hosted URL selection, credentials
and readiness to the installed client and the Main Sequence SDK. They check
again after idle periods, even in a long-lived process.

Remove application wake loops, health or runtime probes before calls, startup
pings and scheduled keep-alives. Do not call release discovery yourself, build
a raw HTTP client, or wrap the operation in a retry loop. Keep unrelated
application health checks independent of MetaTables.

## Decide how long the caller can wait

- In a library, preserve the caller's SDK deadline and let typed errors reach
  the caller. A verified incoming SDK deadline applies automatically when the
  service uses Main Sequence request identity middleware.
- At an API or Job boundary, use `request_deadline(seconds)` for the work that
  shares one budget. Choose a value that leaves time to answer the caller.
  An earlier deadline wins. Keep page iteration inside the scope.
- Readiness can wait up to five minutes by default. A shorter remaining request
  or transfer budget wins. Use `api_endpoint_scope(discovery_timeout=...)` from
  `metatables` only to cap readiness separately. A database statement timeout
  alone cannot bound the wait for startup.

For example, a FastAPI service already has a `prices` table for this caller.
Call this synchronous helper from the route. It gives the read up to eight
seconds of SDK time and reports readiness and transfer timeouts separately.

```python
from math import ceil

from fastapi import HTTPException
from mainsequence.client import request_deadline
from metatables import ApiReadinessTimeout, MetaTable, TransferDeadlineError


def read_prices(prices: MetaTable):
    try:
        with request_deadline(8):
            return prices.read_rows(columns=["symbol", "price"], limit=100)
    except ApiReadinessTimeout as error:
        headers = {}
        if error.retry_after_ms is not None:
            headers["Retry-After"] = str(max(1, ceil(error.retry_after_ms / 1000)))
        raise HTTPException(
            status_code=503, detail={"code": error.code}, headers=headers
        ) from error
    except TransferDeadlineError as error:
        raise HTTPException(status_code=504, detail={"code": "read_timeout"}) from error
```

In an async handler, use a context-preserving worker such as
`await asyncio.to_thread(read_prices, prices)` for the synchronous call.

## Decide what the result means

| Signal | Caller action |
| --- | --- |
| The SDK can still wait | Let the same call continue. The SDK follows platform retry hints within the remaining budget. |
| `ApiStartingError` (`dependency_starting`) | The platform confirmed a wake. Stop this attempt. Forward the retry hint when available for a safe read. |
| Other `ApiReadinessTimeout` (`dependency_checking`) | Readiness is unconfirmed. Stop and preserve the distinct code. |
| Other `ApiResolutionError`, authorization or validation failures | Surface the cause. Check the target Environment, deployment, permissions or inputs. |
| `TransferDeadlineError` on a read | Report the read timeout. The example uses HTTP 504. |
| A transport failure or HTTP 503 alone | These do not establish that the service is starting. Preserve the failure and check the operation's outcome. |

`ApiStartingError` is a subclass of `ApiReadinessTimeout`. Both report
`dispatched=False` for the **pending request only**. Never replay a whole Job,
transaction sequence or multi-chunk upload on that basis. On
`TransferOutcomeUnknown`, reconcile the write first. For uploads, preserve
the operation UUID and chunk key and check `upload_receipt()`.

When testing a consumer, simulate a successful call, both readiness errors and
an uncertain write. Assert one client invocation per operation, no separate
probe and no automatic write replay.

See [hosted connection and deadlines](https://mainsequencecorp.github.io/MetaTables/client/installation-and-connection/#when-a-hosted-api-is-asleep)
and [transfer recovery](https://mainsequencecorp.github.io/MetaTables/client/bounded-transfers/).
