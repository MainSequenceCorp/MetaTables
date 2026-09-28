# Install and connect

MetaTables requires Python 3.13 or newer. The distribution installs both the
`metatables` Python client and the API's `api` package. Using a remote API does not
require running another service locally.

## Current SDK prerequisite

This development version needs SDK DataSource directory/runtime access, independent
Git source context from SDK ADR 0035, backend-owned authorization without expected
ownership arguments, neutral DataSource Environment metadata, and the optional
caller-assertion verifier. These interfaces currently live in the
local SDK checkout on `metatables_removal`; no compatible published release or immutable revision has
been selected yet. A version number alone does not establish compatibility.

Install that SDK first, with its `server` extra, then MetaTables:

```bash
# Set this to the compatible SDK checkout on your machine.
export MAINSEQUENCE_SDK_PATH=/path/to/mainsequence-sdk
python -m pip install -e "${MAINSEQUENCE_SDK_PATH}[server]"
python -m pip install -e .
python -m metatables.sdk_compat
```

The final command checks the actual required interfaces without making network
requests. Keep the editable SDK installed while developing this checkout.
Release packaging must select and verify a published artifact or immutable SDK
revision before promising reproducible public installation.

Local SQLite storage uses the standard library driver and needs no optional storage extra.

## Connect to an API

Authenticate through the SDK, and set the MetaTables API origin separately:

```bash
mainsequence login
export METATABLES_API_URL=https://your-metatables-api.example
metatables --json meta-table detail TABLE_UID
```

`METATABLES_API_URL` is the actual base URL mounting `/meta-tables` and related
routes. The checked-in API mounts them at its root. If a deployment adds a path
prefix, include that prefix in the value. No default MetaTables URL is inferred
from SDK endpoint configuration.

The client uses the SDK's session and refresh behavior for hosted requests. The
platform ingress supplies the caller proof consumed by the API. Direct callers
cannot replace that proof with an unsigned user UID.

For a [local API](../operations/local-runtime.md), use a loopback HTTP URL and the
same `METATABLES_LOCAL_TOKEN` in the server and client processes. The client sends
that token only to a loopback HTTP target. SDK authentication and
Git source facts are required locally, while a registered platform branch or
Environment is unnecessary for local table operations.

## Keep the scopes explicit

Use SDK configuration for platform authentication and repository identity. Use
`METATABLES_API_URL` for table operations. The API selects the effective DataSource. The client discovers its scope and
dialect through `/runtime-context/`. Never point the SDK session
at the MetaTables URL to make table requests work.

## Response and DataSource compatibility

This branch exposes `environment_uid` and `environment_name` in MetaTables
responses. Local resources use `scope_kind="local_workspace"` and their stable
`scope_uid`; their platform `environment_uid` is null. Update response consumers
together with the API and client.

`metatables.DataSource` describes the effective API source and provides table
operations through that API. Use `mainsequence.client.DataSource` for platform
directory or workload connection calls. The two resources have separate APIs.
For existing local catalogs, follow [local-store adoption](../operations/local-runtime.md#adopt-an-existing-local-store)
before restarting the local API.
