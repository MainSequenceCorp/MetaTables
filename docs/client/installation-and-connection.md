# Install and connect

MetaTables requires Python 3.13 or newer. Its PyPI distribution is named
`mainsequence-metatable`; Python imports and the CLI are named `metatables`.
The distribution installs both the
`metatables` Python client and the API's `api` package. Using a remote API does not
require running another service locally.

## Current SDK prerequisite

This development version needs platform Secrets, independent Git source context,
and the SDK caller-assertion verifier. These interfaces currently live in the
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
Git source facts are required locally, while platform branch
registration is unnecessary for local table operations.

## Keep the scopes explicit

Use SDK configuration for platform authentication and repository identity. Use
`METATABLES_API_URL` for table operations. The API selects the effective DataSource. The client discovers its storage capabilities and
dialect through `/runtime-context/`. Never point the SDK session
at the MetaTables URL to make table requests work.

## Response and DataSource compatibility

MetaTables responses contain resource and DataSource identity without platform
Environment or generic scope fields. Local runtime context carries Git provenance
for workspace validation. Update response consumers
together with the API and client.

`metatables.DataSource` registers and manages sources through this API and provides
table operations. Connection configuration references ordinary platform Secrets
by UID; the API resolves their values through the SDK. See [DataSources](../concepts/data-sources.md).
For existing local catalogs, follow [local-store adoption](../operations/local-runtime.md#adopt-an-existing-local-store)
before restarting the local API.
