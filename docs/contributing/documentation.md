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

Architecture decisions live under `docs/adr/client/` or `docs/adr/api/`, according
to the component that owns the behavior. Use one project-wide ADR number sequence,
state decision and implementation status separately, and update the ADR index and
site navigation. Link decisions across components instead of mixing client
transport selection with API runtime or storage policy. Keep platform SDK
decisions in the SDK repository.

1. Update behavior and relevant tests together.
2. Update the authored concept/workflow pages and the capability inventory.
3. Keep runnable examples in `src/metatables/examples/` and exercise them in `tests/examples`.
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
inside the documentation site; edit their originals in `src/metatables/examples/`.

The test suite rejects stale generated artifacts. The documentation checker
validates local Markdown links, heading links, Python-block syntax, and skill
references. These checks complement behavioral example tests; compiling a code
block alone does not establish that its network prerequisites exist.

## Client usage skills

The skills under `src/metatables/_client_skills/` guide applications consuming the installed
MetaTables Python client. Their scope is application authoring and client usage.
Client-library development, this repository's tooling, and API/server implementation
belong to their component documentation and project instructions.

| Skill path | Client workflow |
| --- | --- |
| `src/metatables/_client_skills/metatables-concept-names/SKILL.md` | How an existing library moves from identifiers to concept names and table names written by hand (ADR 0041). |
| `src/metatables/_client_skills/metatables-hosted-requests/SKILL.md` | Hosted client calls, automatic wake, caller deadlines, readiness errors and safe recovery. |
| `src/metatables/_client_skills/metatables-local-development/SKILL.md` | Local-first application development, runtime/DataSource checks, isolated verification and explicit return to the environment. |
| `src/metatables/_client_skills/metatables-meta-tables/SKILL.md` | Every attribute of a table model and its rules, including names, descriptions, labels and column metadata (ADR 0018); external registration, governed queries and client access operations. |
| `src/metatables/_client_skills/metatables-migrations/SKILL.md` | Application-owned Alembic providers, offline revisions, shared migration execution, timing diagnostics and recovery for managed application tables. |
| `src/metatables/_client_skills/metatables-table-discovery/SKILL.md` | Table search. |
| `src/metatables/_client_skills/metatables-time-index-table-updates/SKILL.md` | Producers, dependencies, incremental frames and existing-table readers. |

Keep invocation names stable and folder names aligned with their skill names.
Preserve the distinct workflows and update sibling references when moving files.
Use the matching client version's supported-capability inventory when deciding
whether an operation can be promised.

The skills are package data, like the SDK's own scaffold skills, and
`metatables copy-metatables-skills` copies them unchanged with the SDK's
`copy_scaffold_skills` into a consuming project's `.agents/skills/metatables/`
namespace. A consuming project has none of this checkout's files, so a skill cites
guides by their documentation-site URL (`[Project] Documentation` in
`pyproject.toml`) and examples by their installed path, `metatables/examples/...`;
it never names a `docs/`, `src/metatables/` or `scripts/` path. Keep anything
maintained specifically for one skill inside that skill's folder.
`scripts/check_docs.py` checks these rules, and the installed-wheel test verifies
delivery outside this checkout.
