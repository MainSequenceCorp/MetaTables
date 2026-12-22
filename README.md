<p align="center">
  <img src="docs/assets/branding/metatables.svg" alt="MetaTables logo" width="80" height="80" />
</p>
<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/branding/mainsequence-dark.png" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/branding/mainsequence-light.png" />
    <img src="docs/assets/branding/mainsequence-light.png" alt="Main Sequence logo" width="280" />
  </picture>
</p>

# MetaTables

Two apps can read the same orders and report different sales totals. One
subtracts refunds. The other doesn't. When every team builds its own tables
and pipelines, those differences multiply.

**MetaTables is a shared, storage-agnostic data layer for applications.**
With its Python client and API, Finance can publish net sales once. Forecasts,
dashboards and alerts can reuse that result and trace it back to its source.

MetaTables integrates with [Main Sequence Software Factory](https://www.main-sequence.io/)
so you and your coding agent can build new apps on data your team already shares.

### Watch MetaTables in action · 3:59

https://github.com/user-attachments/assets/0433a17b-0053-40bb-9f82-9303ba496831

[Open the video](https://github.com/user-attachments/assets/0433a17b-0053-40bb-9f82-9303ba496831) · [English captions](docs/assets/video/metatables.en.vtt)

## Start here

Install `mainsequence-metatable` from PyPI. The Python import and CLI are both
named `metatables`. See [publishing](docs/contributing/releasing.md) for SDK
requirements and releases.

- [Install and connect](docs/client/installation-and-connection.md), including the complete local CLI workflow.
- [Understand the concepts](docs/concepts/architecture.md) and [identity and scope](docs/concepts/identity-and-scope.md).
- [Understand the security model](docs/security/index.md): administration, roles on namespaces and tables, and implementation status.
- [Follow the market-data tutorial](docs/client/tutorial.md) with its complete examples folder.
- [Define and migrate managed tables](docs/client/define-and-migrate-tables.md).
- [Register existing tables](docs/client/register-existing-tables.md).
- [Manage DataSources](docs/concepts/data-sources.md): PostgreSQL, MySQL and MSSQL configuration, driver setup, examples and current operation limits.
- [Build an updater](docs/client/build-an-updater.md) or [read an existing time-index table](docs/client/read-existing-time-index-tables.md).
- [Run the API locally](docs/operations/local-runtime.md) or [operate a hosted API](docs/operations/hosted-runtime.md).

The [documentation index](docs/index.md) separates client, API, operations, and
contributor guides. The [capability reference](docs/reference/capabilities.md)
records implemented and unavailable operations, including inherited methods and
CLI commands. Runnable guide assets live in [examples](src/metatables/examples/README.md).

## Client skills

Copy the installed client's skills into a consuming application explicitly:

```bash
metatables copy-metatables-skills --path /path/to/application
```

The local development skill guides application work through local SQLite setup,
verified test writes, and an explicit switch back to the intended environment.
The other skills cover table contracts, application migrations and producers.

The command uses the Main Sequence SDK helper, writes to
`.agents/skills/metatables/`, and records the client version. It works without
login or an API. Use `--dry-run` to preview the copy, or put global `--json` before
the command for structured output. See [installation](docs/client/installation-and-connection.md#copy-client-skills-into-an-application)
for refresh behavior and the bundled references.

## Development

Python 3.13 or newer is required. The package selects the published compatible SDK:

```bash
python -m pip install -e '.[dev,docs]'
python -m metatables.contracts.sdk
python -m pytest -q
python -m scripts.check_project
mkdocs build --strict
```

Physical PostgreSQL checks use explicitly configured disposable databases;
see [testing](docs/contributing/testing.md). No separate frontend is needed to
use the Python client or run the API.

## License

MetaTables is licensed under the PolyForm Shield License 1.0.0. See
[LICENSE](LICENSE) for the complete terms.
