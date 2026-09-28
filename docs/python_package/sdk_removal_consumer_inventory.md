# SDK branch MetaTables removal consumer inventory

Source checkout: `mainsequence-sdk` branch `metatables_removal`, revision `a91d171ea97bf3d974037a578c53de1262007ff5`; branch clean at inspection. This inventory identifies SDK code outside the two mirrored MetaTables trees that must remain coherent when those trees are removed **after** the new package port. It authorizes no deletion now.

| SDK file outside removed trees | Static references to address |
| --- | --- |
| `mainsequence/client/__init__.py` | from .metatables (1), META_TABLES_CONSTANTS (2) |
| `mainsequence/client/base.py` | "TimeIndexMetaTable": (1), "TimeIndexTableUpdate": (1) |
| `mainsequence/client/utils.py` | META_TABLES_CONSTANTS (3) |
| `mainsequence/client/models_foundry.py` | from .metatables (4) |
| `mainsequence/cli/migrations.py` | mainsequence.meta_tables (1), mainsequence.client.metatables (1) |
| `mainsequence/cli/cli.py` | mainsequence.client.metatables (2), TIME_INDEX_TABLE_MODEL_REF (6), META_TABLE_MODEL_REF (2) |
| `mainsequence/cli/api.py` | mainsequence.client.metatables (35) |

The SDK CLI embeds model module strings used by many MetaTable and TimeIndex commands. The branch must replace or retire those commands deliberately, preserving non-TS commands. `client/__init__.py` star exports the old MetaTables package; `models_foundry.py` imports its DataSource/update models; shared `base.py` and `utils.py` contain TS endpoint/constants entries. Deleting the two trees without resolving these edges would break imports or CLI behavior.

## Existing SDK tests with direct old-package references (18 files)

| Test file | Literal old-package references |
| --- | ---: |
| `tests/test_canonical_api_route_contract.py` | 3 |
| `tests/test_cli.py` | 19 |
| `tests/test_cli_migrations.py` | 6 |
| `tests/test_code_repository_runtime_context.py` | 2 |
| `tests/test_dependency_extras.py` | 2 |
| `tests/test_environment_response_contracts.py` | 1 |
| `tests/test_filter_normalization.py` | 12 |
| `tests/test_meta_table_migrations.py` | 11 |
| `tests/test_meta_tables_client_models.py` | 2 |
| `tests/test_meta_tables_sqlalchemy_contracts.py` | 10 |
| `tests/test_pod_project_resolution.py` | 2 |
| `tests/test_schema_names.py` | 1 |
| `tests/test_time_index_table_access_dimension_audit.py` | 5 |
| `tests/test_time_index_table_update_configuration.py` | 3 |
| `tests/test_time_index_table_update_configuration_client.py` | 6 |
| `tests/test_time_index_table_update_hard_cut.py` | 6 |
| `tests/test_update_runner_uid_runtime.py` | 1 |
| `tests/test_update_statistics.py` | 2 |

Before SDK branch removal, classify each test as a new-package parity test, a legacy compatibility test, or an obsolete SDK-only test. Do not delete tests merely to make the branch pass. No test suite has been run during this implementation pass, per the owner request.
