# Authentication and errors

## Hosted requests

The API's request boundary calls the verifier from `mainsequence[server]` for
platform-signed caller assertions. The SDK owns issuer, key discovery, claim,
release, Environment, signature, and expiry verification. MetaTables only maps
its verified identity and exceptions into request context and HTTP responses.
Unsigned user headers are not identity evidence.

After verification, MetaTables resolves active application Team membership and
evaluates current table/namespace grants in the verified Environment. Platform
ownership and membership authorization belongs to the platform backend. An
unavailable catalog fails closed; no replicated membership row is required. Source access uses a separate
SDK workload identity after the caller's resource operation is authorized.

## Local requests

A local server binds only a loopback listener supplied by `metatables serve
--local`. Startup resolves the developer's SDK identity once. Each request checks
loopback peer, exact Host, the private local process token, and browser-origin
policy. Hosted caller assertions are rejected in local mode; request headers
cannot choose an authentication mode or supply another user.

`METATABLES_LOCAL_ALLOWED_ORIGINS` lists exact loopback browser origins with ports.
The default permits no browser-origin write requests. Native requests without
browser headers use the token and listener checks. Cross-site requests remain
rejected even if another check passes. This is request admission, not a promise
of arbitrary cross-origin browser support.

## Common responses

| Status | Meaning |
| --- | --- |
| 400 | Invalid operation or physical SQL validation/execution rejection. |
| 401 | Missing or invalid caller proof/token. |
| 403 | Request boundary, source access mode, or operation scope denied. |
| 404 | Resource missing or not visible to the current actor. |
| 409 | Lifecycle, capability, protection, reference, or physical-state conflict. |
| 422 | Request/schema validation failure. |
| 503 | Catalog, SDK verification/source access, physical connection, or an uncertain operation outcome is unavailable. |

Most framework errors use a `detail` field. Some domain operations provide a
structured code and field information. Raw-query validation errors can be returned
inside an `ok: false` result envelope; a 200 response alone does not mean that
query execution succeeded. Batch finalization also carries per-table results.
Read each operation's response schema rather than assuming one universal envelope.

Never log SDK runtime responses, caller proofs, database passwords, migration
credentials, or TLS key material. Error translation exposes safe messages/codes.
An unknown physical commit outcome requires reconciliation, not a blind retry.
