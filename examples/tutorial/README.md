# MetaTables market tutorial

Follow the [walkthrough](../../docs/client/tutorial.md) from the repository root.
It teaches one path: define three related tables, migrate them, seed instruments,
run a price updater and its dependent return updater, then read the published data.
All table, migration, updater, and reader operations import the `metatables` library.

| File | Purpose |
| --- | --- |
| [tables.py](tables.py) | Asset, daily adjusted close, and daily return contracts. |
| [migrations/](migrations/__init__.py) | Provider, selected models, and a complete initial Alembic revision. |
| [frames.py](frames.py) | Pure fixture loading and per-symbol return calculation. |
| [updaters.py](updaters.py) | Incremental producers with an explicit dependency. |
| [operations.py](operations.py) | Bound/scoped asset seeding and producer-independent reads. |
| [data/](data/README.md) | Unchanged recorded CSV and provenance. |

Start without a server:

```bash
python -m examples.tutorial preview
```

Expect **69 price rows** and **66 return rows**. Continue with the walkthrough
before running the API-dependent commands. The folder is a repository example;
it is included in the source distribution, rather than installed as a Python
package by the MetaTables wheel.
