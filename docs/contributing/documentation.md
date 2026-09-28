# Maintaining the documentation

Explain current product behavior in the order a user needs it: concepts, a client
workflow, API behavior, and operations. The overview must stand on its own. Keep
implementation history out of user guides and use version-control history when
investigating past changes.

The Python client and API are separate surfaces. Explain who owns identity,
storage, grants, schema changes, and execution before showing commands. Keep table
UIDs, logical identifiers, physical names, catalog namespaces, and updater hashes
distinct. Describe unsupported behavior explicitly rather than implying that an
inherited method guarantees an endpoint.

## Change workflow

1. Update behavior and relevant tests together.
2. Update the authored concept/workflow pages and the capability inventory.
3. Keep runnable examples in `examples/` and exercise them in `tests/examples`.
4. Regenerate references and check links, imports, examples, and the site.

```bash
python -m scripts.build_reference
python -m scripts.check_client_api_coverage
python -m scripts.check_boundaries
python -m scripts.check_docs
python -m pytest -q
mkdocs build --strict
```

The reference generator derives HTTP paths and schemas from `create_app`, Python
exports from `metatables.__all__`, and CLI arguments from Typer. Capability status
is maintained deliberately in the inventory because reflection cannot establish
behavioral support. The generator also publishes copies of tested example assets
inside the documentation site; edit their originals in `examples/`.

The test suite rejects stale generated artifacts. The documentation checker
validates local Markdown links, heading links, Python-block syntax, and skill
references. These checks complement behavioral example tests; compiling a code
block alone does not establish that its network prerequisites exist.

Repository skills point to maintained guides and source-of-truth examples. Update
those references when moving pages, and preserve their distinct scope: table
contracts, migration lifecycle, or updater production. Use the supported-capability
inventory when deciding whether an operation can be promised.
