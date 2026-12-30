# ADR 0033: A client call to the API is a span of the caller's trace

Status: Accepted.

Implementation status: implemented on development. Tested against a local HTTP
server; no call was made to a hosted API.

Owner: MetaTables client. The API does not change.

Related decisions: [ADR 0003](0003-api-endpoint-resolution.md) (how the client finds
the API and its access), SDK
[ADR 0042](https://github.com/mainsequence-sdk/mainsequence-sdk/blob/main/docs/adr/0042-the-sdks-hops-in-a-platform-trace.md)
(every call to the platform is a span) and its amendment for calls a library sends
itself.

## Context

Since `mainsequence` 9.0.43, the SDK's own calls to the platform are spans. Each one
sends a `traceparent` naming its own span, plus the current `baggage` (the caller
context, SDK ADR 0040), and writes one `dependency.call.completed` or
`dependency.call.failed` line. The SDK sends that context only to the origin of
`MAINSEQUENCE_ENDPOINT` and to the release addresses it calls itself.

The client finds the hosted API's release and its access as in ADR 0003, then sends
its calls to the release's address with its own sessions. Before 9.0.42 the SDK sent
the caller's `traceparent` to every URL, so these calls still joined the caller's
trace. From 9.0.42 they carry no trace context and write no line. The development
API's request logs show the change: every request continued a caller's trace until
2026-11-27 10:36 UTC, and every request since has started a new one. As a result:

- every API request starts a new trace;
- the trace of the request, Job run or Agent turn that called MetaTables stopped at
  the call;
- the caller context never reached the API;
- the caller's logs had no line with the call's duration or outcome.

ms-markets had the same gap
([MainSequenceMarkets#160](https://github.com/mainsequence-projects/MainSequenceMarkets/issues/160)).

## Decision

1. **Each send to the hosted API is one span.** The client wraps it in the SDK's
   public `mainsequence.instrumentation.dependency_call("release", method, path,
   name=<release uid>)`. It sends the span's `traceparent` and `baggage`, and sets
   the answer's status, so the SDK writes the call's line. `path` is the part of the
   URL after the release's address, so `route` reads, for example,
   `/time-index-meta-tables/{uid}/read/`.
2. **One place covers every call.** The release session's `send` covers resource
   calls, both the client's own and those the SDK's object methods send through it.
   `data_request` covers data calls. A data call's span stays open until its body is
   read, so `duration_ms` includes the transfer.
3. **One send, one span.** A retried read, or a resend after a refused credential,
   is a new span with its own line.
4. **Only the release's address gets the context.** A local development API
   (`METATABLES_API_URL` or the local launcher's token) gets no trace headers and no
   line, and neither does a URL outside the release's address.
5. **The client keeps its own access.** Discovery, the wait through a rollout
   ([MetaTables#108](https://github.com/MainSequenceCorp/MetaTables/issues/108)),
   the not-deployed error and the release credential stay as ADR 0003 describes.
   `ResourceRelease.call`, which ms-markets uses, also makes the span, but it takes
   the access from the SDK's own cache. When that access is cold, it asks the
   platform itself and fails at once while the API redeploys, which would undo #108.
   The span and its line are the same either way.

`dependency_call` arrived in `mainsequence` 9.0.44; the package requires 9.0.49 for other
reasons ([Publishing](../../contributing/releasing.md)).

**Amendment 2026-11-28.** SDK 9.0.46 removed the reason in point 5
([mainsequence-sdk#269](https://github.com/mainsequence-sdk/mainsequence-sdk/issues/269)).
Per that issue the platform keeps a serving release `ready` through a rollout. The SDK's
wait now asks again whenever the platform's answer carries `retry_after_ms`, retries a
failed ask, and raises `ReleaseNotDeployedError` for a release with no active revision.
Moving the client onto `ResourceRelease.call` is now possible and is a separate change.

**Amendment 2026-12-30.** SDK ADR 0044 adds streamed responses to
`ResourceRelease.request()`. This supersedes the manual span and credential
handling in points 1 and 5. The SDK sends catalog requests and data transfers,
keeps the span open while the caller reads the response, and passes the
remaining deadline to the API. MetaTables still checks decoded byte limits.

## Consequences

- An updater run, a Markets request or an Analyst turn that calls MetaTables now
  continues into the API: the API's gateway and request lines carry the caller's
  `trace_id`, and the caller's logs have one `dependency.call.*` line for each send.
- The client writes one extra log line for each API call it makes.
- The SDK supplies `Mainsequence-Request-Timeout-Ms` on each hosted send.
