# External identity and DataSource references

The catalog stores UID references to Django-owned Organizations, Environments,
DataSources, CodeRepositoryBranches, Users, and Teams. It does not create
foreign keys into Django's database. The new application must later define
what happens when any referenced UID no longer resolves.

The FastAPI [caller assertion verifier](../permissions/caller_assertions.md)
now establishes the inbound actor at an HTTP dependency. The User/Team
User API adapter, actor-aware outbound Django calls, and complete operation
permission checks remain open. The narrow [Django DataSource adapter](django_data_sources.md)
is now implemented. PostgreSQL connection handling and an internal table-creation adapter are also implemented; other physical SQL operations and the credential response/client wiring remain open. Internal short-lived PostgreSQL role issuance is implemented. Internal local
MetaTable/Namespace grant evaluation is implemented but is not yet admitted
through authenticated HTTP. No
internal catalog method or MetaTables data operation is mounted as a FastAPI
endpoint. A production caller must never pass unverified UIDs directly to
catalog methods. Existing release UID `fapi` DNS is reused.

DataSource deletion in Django will eventually leave physical tables and rows
untouched. The MetaTables service will have to handle its catalog references
to such a DataSource explicitly. That behavior has not been implemented.

## DataSource admission rules checkpoint

The [storage admission module](../../api/backend/domain/data_source_rules.py)
ports Django's `read_write`, `read_only`, and `disabled` decisions and the
current concrete DataSource capability names. It preserves the three relevant
error codes: `data_source_runtime_access_disabled` and
`data_source_write_blocked` (403), and `unsupported_data_source_capability`
(409). This object represents trusted DataSource facts, with no database password
or connection URI. The current Django DataSource API exposes `class_type` and
storage access mode; concrete capabilities are static by class and can be
mapped from those fields. Its editor response supplies PostgreSQL host, port,
database, user, SSL mode, and schema, while a separate password-reveal action
supplies the password. Both actions require the Connections Organization-admin
operation, which excludes service identities. Configured TLS CA/client
certificate/key material is absent from their responses. A revision-bound
runtime credential can authenticate to ordinary DRF routes. Django binds it
to the release creator, so that creator's Connections role determines access
to these actions; test the target release credential before choosing a change.

[Django issue #629](https://github.com/Main-Sequence-Server-Side/tdag-django/issues/629)
now has a release-granted private endpoint returning current capabilities,
connection fields, password, and configured TLS material. The
[adapter contract](django_data_sources.md) validates its response and fetches
each source anew after local MetaTables authorization. Grant provisioning, other physical SQL operations, deployed TLS connection verification, and scoped
schema-migration credential response/client wiring remain open. See [PostgreSQL table creation](../operations/postgresql_table_creation.md) and [migration credentials](../operations/migration_credentials.md).
