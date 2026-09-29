# Install and connect

MetaTables requires Python 3.13 or newer. Its PyPI distribution is named
`mainsequence-metatable`; Python imports and the CLI are named `metatables`.
The distribution installs both the
`metatables` Python client and the API's `api` package. Using a remote API does not
require running another service locally.

## Current SDK prerequisite

This development version needs platform Secrets, independent Git source context,
and the SDK caller-assertion verifier. The API also requires User responses with
`is_organization_admin` and `active_team_uids`, exposed as read-only fields by the
compatible platform deployment. These are facts consumed by MetaTables grants;
the SDK does not evaluate MetaTables permission policy. Automatic hosted discovery additionally
requires the exact-name `ResourceRelease` filter and `resolve_runtime_access()`.
These interfaces currently live in the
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

## Copy client skills into an application

After installing MetaTables, explicitly copy its two client usage skills into a
consuming project:

```bash
metatables copy-metatables-skills --path /path/to/application
metatables copy-metatables-skills --path /path/to/application --dry-run
metatables --json copy-metatables-skills --path /path/to/application
```

`--path` defaults to the current directory. This command uses the SDK's
`copy_scaffold_skills` helper and needs no login or running API. Importing
`metatables` does not copy skills.

The destination is `<application>/.agents/skills/metatables/`. It contains the
table and time-index updater skills, with matching guide/example snapshots in each
skill's `references/` folder. The installed client version is recorded in
`PINNED_FROM.txt`. The application migration workflow is owned by the Main
Sequence SDK scaffold at
`.agents/skills/mainsequence/data_publishing/meta_table_migrations/SKILL.md`;
the executable migration implementation remains in this package. Skills for API
implementation or MetaTables project development are outside this bundle.

Rerunning the command replaces matching skill folders, including local edits to
those folders, and preserves unrelated skill folders and namespaces. Use
`--dry-run` to inspect the selected folders without writing to the application.
Run this command against a consuming project outside the MetaTables source
checkout. After upgrading the client, rerun it to refresh the copied bundle.

## Connect to an API

Authenticate through the SDK. With no explicit URL, the client reads the API
deployment name from the workflow bundled with MetaTables, finds exactly one
visible FastAPI release through the SDK, and caches its endpoint in this process:

```bash
mainsequence login
unset METATABLES_API_URL
metatables --json meta-table detail TABLE_UID
```

To select an explicit endpoint, set `METATABLES_API_URL`. It overrides discovery,
including an already cached deployment. It is the base URL mounting `/meta-tables` and related
routes. The checked-in API mounts them at its root. If a deployment adds a path
prefix, include that prefix in the value:

```bash
export METATABLES_API_URL=http://127.0.0.1:18473
```

The name comes from `.mainsequence/workflows/metatables-api.yaml` in the
MetaTables repository, packaged unchanged with installed clients. No deployment
UID or name variable is needed in consuming projects. Missing or ambiguous
deployments fail clearly. Apply the workflow before using hosted discovery;
having the Python package installed does not create a deployment.

Call `metatables.endpoint.reset_api_endpoint()` or restart the process to resolve
again. This rereads the workflow in editable installs; a wheel uses its packaged
snapshot. Renamed deployment declarations require the matching package build.
See [client ADR 0003](../adr/client/0003-api-endpoint-resolution.md).

The client uses SDK-issued release access for automatically discovered deployments,
separate from the platform session. SDK request handling renews rejected release
credentials for the same target without repeating name discovery. Explicit URLs
retain the existing SDK session behavior. The
platform ingress supplies the caller proof consumed by the API. Direct callers
cannot replace that proof with an unsigned user UID.

For a [local API](../operations/local-runtime.md), use a loopback HTTP URL and the
same `METATABLES_LOCAL_TOKEN` in the server and client processes. The client sends
that token only to a loopback HTTP target. SDK authentication and
Git source facts are required locally, while platform branch
registration is unnecessary for local table operations.

## Keep the scopes explicit

Use SDK configuration for platform authentication and repository identity. Use
automatic deployment discovery or `METATABLES_API_URL` for table operations. The API selects the effective DataSource. The client discovers its storage capabilities and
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
Earlier development databases require [recreation from the current baseline](../operations/catalog-migrations.md#development-schema-baseline).
