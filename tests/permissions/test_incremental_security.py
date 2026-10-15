"""A catalog change applies only the grants it changed (ADR 0007, amended 2026-10-09)."""

from types import SimpleNamespace
from uuid import uuid4

from metatables.api.backend.backends.access import manifest_changes
from metatables.api.backend.backends.postgresql_access import PostgreSQLAccess


def manifest(roles=(), memberships=(), privileges=()):
    return {
        "roles": {name: {"login": login, "write": write} for name, login, write in roles},
        "memberships": [list(row) for row in memberships],
        "privileges": [list(row) for row in privileges],
    }


BASE = manifest(
    roles=[("login_a", "a", False), ("user_a", None, False), ("ns_r", None, False)],
    memberships=[("login_a", "user_a"), ("user_a", "ns_r")],
    privileges=[("ns_r", "public", "prices", False)],
)


def test_an_unchanged_manifest_changes_nothing():
    changes = manifest_changes(BASE, BASE)
    assert not changes.reset and not changes.retired
    assert changes.grant_memberships == changes.grant_privileges == ()
    assert changes.revoke_memberships == changes.revoke_privileges == changes.revoke_schemas == ()


def test_a_new_table_grants_only_its_privilege():
    desired = manifest(
        roles=[("login_a", "a", False), ("user_a", None, False), ("ns_r", None, False)],
        memberships=[("login_a", "user_a"), ("user_a", "ns_r")],
        privileges=[("ns_r", "public", "prices", False), ("ns_r", "public", "rates", False)],
    )
    changes = manifest_changes(BASE, desired)
    assert not changes.reset
    assert changes.grant_privileges == (("ns_r", "public", "rates", False),)
    assert changes.grant_memberships == ()


def test_a_new_person_rebuilds_only_their_roles():
    desired = manifest(
        roles=[("login_a", "a", False), ("user_a", None, False), ("ns_r", None, False),
               ("login_b", "b", False), ("user_b", None, False)],
        memberships=[("login_a", "user_a"), ("user_a", "ns_r"), ("login_b", "user_b")],
        privileges=[("ns_r", "public", "prices", False)],
    )
    changes = manifest_changes(BASE, desired)
    assert changes.reset == {"login_b", "user_b"}
    assert changes.grant_memberships == (("login_b", "user_b"),)
    assert changes.grant_privileges == ()


def test_a_revoked_table_revokes_the_table_and_its_last_schema_usage():
    desired = manifest(
        roles=[("login_a", "a", False), ("user_a", None, False), ("ns_r", None, False)],
        memberships=[("login_a", "user_a"), ("user_a", "ns_r")],
    )
    changes = manifest_changes(BASE, desired)
    assert changes.revoke_privileges == (("ns_r", "public", "prices", False),)
    assert changes.revoke_schemas == (("ns_r", "public"),)


def test_a_write_change_revokes_then_grants():
    desired = manifest(
        roles=[("login_a", "a", False), ("user_a", None, False), ("ns_r", None, False)],
        memberships=[("login_a", "user_a"), ("user_a", "ns_r")],
        privileges=[("ns_r", "public", "prices", True)],
    )
    changes = manifest_changes(BASE, desired)
    assert changes.revoke_privileges == (("ns_r", "public", "prices", False),)
    assert changes.grant_privileges == (("ns_r", "public", "prices", True),)
    assert changes.revoke_schemas == ()


def test_a_retired_role_is_rebuilt_with_nothing_and_its_members_lose_it():
    desired = manifest(
        roles=[("login_a", "a", False), ("user_a", None, False)],
        memberships=[("login_a", "user_a")],
    )
    changes = manifest_changes(BASE, desired)
    assert changes.retired == {"ns_r"}
    assert changes.revoke_memberships == (("user_a", "ns_r"),)
    # The retired role's own privilege goes with its rebuild.
    assert changes.revoke_privileges == ()


def test_a_changed_role_definition_rebuilds_it_and_grants_it_everything_again():
    desired = manifest(
        roles=[("login_a", "a", True), ("user_a", None, False), ("ns_r", None, False)],
        memberships=[("login_a", "user_a"), ("user_a", "ns_r")],
        privileges=[("ns_r", "public", "prices", False)],
    )
    changes = manifest_changes(BASE, desired)
    assert changes.reset == {"login_a"}
    assert changes.grant_memberships == (("login_a", "user_a"),)


def test_an_incomplete_previous_manifest_means_the_full_rebuild():
    assert manifest_changes({}, BASE) is None
    assert manifest_changes({"roles": {}}, BASE) is None


class Result:
    def __init__(self, value=None, rows=()):
        self.value, self.rows = value, list(rows)

    def scalar(self):
        return self.value

    def first(self):
        return self.rows[0] if self.rows else None

    def all(self):
        return self.rows

    def scalars(self):
        return SimpleNamespace(all=lambda: self.rows)


class RecordingConnection:
    """Answers the catalog queries apply makes and records every statement.

    ``roles`` and ``state`` are what the role and security-state reads return;
    left empty, the database has no MetaTables roles or grants yet.
    """

    def __init__(self, roles=(), state=()):
        self.statements = []
        self.round_trips = 0
        self.roles, self.state = list(roles), list(state)
        self.engine = SimpleNamespace(hide_parameters=False)
        self.info = {}

    def exec_driver_sql(self, statement):
        # A batch sends its statements, separated by ";\n", in one round trip.
        self.round_trips += 1
        self.statements.extend(statement.split(";\n"))
        if statement == "SELECT current_database()":
            return Result("metatables")
        return Result(rows=[])

    def execute(self, statement, parameters=None):
        self.round_trips += 1
        sql = str(statement)
        self.statements.append(sql)
        if "rolsuper OR" in sql:
            return Result(rows=self.roles)
        if "'member'" in sql:
            return Result(rows=self.state)
        if sql.startswith("SELECT to_reg"):
            return Result(True)
        return Result(rows=[])

    def changes(self):
        return [s for s in self.statements if s.startswith(("GRANT", "REVOKE", "CREATE", "ALTER"))]


SOURCE_UID = uuid4()


def access():
    source = SimpleNamespace(uid=SOURCE_UID, class_type="postgresql",
                             connection=SimpleNamespace(password="test-only", default_schema="public"))
    return PostgreSQLAccess(SimpleNamespace(source=source))


def apply(previous, desired, *, full, roles=(), state=()):
    connection = RecordingConnection(roles, state)
    access().apply(SimpleNamespace(connection=lambda: connection), desired, previous, full=full)
    return connection.changes()


def role_row(name, login=False):
    return SimpleNamespace(rolname=name, elevated=False, rolcreaterole=False, rolinherit=True,
                           rolconnlimit=8, rolcanlogin=login, forever=login)


def state_row(kind, role, object_kind=None, schema=None, name=None, privilege=None, *, owned=True):
    return SimpleNamespace(kind=kind, role=role, object_kind=object_kind, schema_name=schema,
                           object_name=name, privilege=privilege, grantable=False, owned=owned)


def grant(role, kind, schema, name, privilege, *, owned=True):
    return state_row("grant", role, kind, schema, name, privilege, owned=owned)


# This login may grant on the public schema and the database.
AUTHORITY = [state_row("authority", None, "SCHEMA", "public"), state_row("authority", None, "DATABASE")]


def matching(plan):
    """The roles and grants a database holds once ``plan`` is applied."""
    invoker = access().role("invoker", "routines")
    logins = [name for name, definition in plan["roles"].items() if definition["login"]]
    roles = [role_row(name, name in logins) for name in plan["roles"]] + [role_row(invoker)]
    state = [*AUTHORITY, *(state_row("member", member, name=parent) for member, parent in plan["memberships"])]
    state += [state_row("member", login, name=invoker) for login in logins]
    state += [grant(login, "DATABASE", None, None, "CONNECT") for login in logins]
    for name, schema, table, write in plan["privileges"]:
        state += [grant(name, "TABLE", schema, table, privilege)
                  for privilege in (("SELECT", "INSERT", "UPDATE", "DELETE") if write else ("SELECT",))]
        state += [grant(name, "SCHEMA", schema, None, "USAGE"), grant(invoker, "SCHEMA", schema, None, "USAGE")]
    return roles, state


def test_postgresql_incremental_apply_issues_only_the_new_grant():
    desired = manifest(
        roles=[("login_a", "a", False), ("user_a", None, False), ("ns_r", None, False)],
        memberships=[("login_a", "user_a"), ("user_a", "ns_r")],
        privileges=[("ns_r", "public", "prices", False), ("ns_r", "public", "rates", False)],
    )
    assert apply(BASE, desired, full=False) == [
        'GRANT USAGE ON SCHEMA "public" TO "' + access().role("invoker", "routines") + '"',
        'GRANT USAGE ON SCHEMA "public" TO "ns_r"',
        'GRANT SELECT ON TABLE "public"."rates" TO "ns_r"',
    ]


def test_postgresql_incremental_apply_of_an_unchanged_manifest_issues_nothing():
    assert apply(BASE, BASE, full=False) == []


def test_postgresql_incremental_apply_revokes_a_removed_table():
    desired = manifest(
        roles=[("login_a", "a", False), ("user_a", None, False), ("ns_r", None, False)],
        memberships=[("login_a", "user_a"), ("user_a", "ns_r")],
    )
    assert apply(BASE, desired, full=False) == [
        'REVOKE ALL ON TABLE "public"."prices" FROM "ns_r"',
        'REVOKE USAGE ON SCHEMA "public" FROM "ns_r"',
    ]


def test_postgresql_full_apply_creates_missing_roles_and_grants_the_plan():
    invoker = access().role("invoker", "routines")
    statements = apply(BASE, BASE, full=True, state=AUTHORITY)
    for name in ("login_a", "user_a", "ns_r", invoker):
        assert f'CREATE ROLE "{name}" NOLOGIN' in statements
    assert 'ALTER ROLE "login_a" LOGIN VALID UNTIL \'infinity\' PASSWORD :password' in statements
    assert 'GRANT "user_a" TO "login_a"' in statements
    assert f'GRANT "{invoker}" TO "login_a"' in statements
    assert 'GRANT CONNECT ON DATABASE "metatables" TO "login_a"' in statements
    assert 'GRANT SELECT ON TABLE "public"."prices" TO "ns_r"' in statements


def test_postgresql_full_apply_of_a_matching_database_sends_nothing():
    roles, state = matching(BASE)
    assert apply(BASE, BASE, full=True, roles=roles, state=state) == []


def test_postgresql_full_apply_changes_only_what_drifted():
    roles, state = matching(BASE)
    state = [row for row in state if (row.kind, row.object_name) != ("member", "user_a")]
    state += [
        grant("ns_r", "TABLE", "public", "other", "SELECT"),  # outside grant on an owned table
        grant("ns_r", "TABLE", "public", "prices", "INSERT"),  # widened outside MetaTables
        grant("ns_r", "TABLE", "shared", "foreign", "SELECT", owned=False),  # another owner's grant
    ]
    assert apply(BASE, BASE, full=True, roles=roles, state=state) == [
        'GRANT "user_a" TO "login_a"',
        'REVOKE ALL ON TABLE "public"."other" FROM "ns_r"',
        'REVOKE ALL ON TABLE "public"."prices" FROM "ns_r"',
        'GRANT SELECT ON TABLE "public"."prices" TO "ns_r"',
    ]


def test_postgresql_full_apply_leaves_usage_and_connect_it_cannot_grant_to_the_administrator():
    # As in production: postgres owns the database and public; PUBLIC has both.
    roles, state = matching(BASE)
    state = [row for row in state if row.kind != "authority" and row.object_kind not in {"SCHEMA", "DATABASE"}]
    assert apply(BASE, BASE, full=True, roles=roles, state=state) == []


def test_postgresql_full_apply_reads_once_and_never_timescale_internals():
    roles, state = matching(BASE)
    connection = RecordingConnection(roles, state)
    access().apply(SimpleNamespace(connection=lambda: connection), BASE, BASE, full=True)
    [read] = [s for s in connection.statements if "'member'" in s]
    assert "_timescaledb_" in read
    # current_database, roles, owned schemas and the security state: no per-grant trips.
    assert connection.round_trips == 4


def test_postgresql_full_apply_sends_a_large_plan_in_few_round_trips():
    desired = {**BASE, "privileges": [["ns_r", "public", f"t{n}", n % 2 == 0] for n in range(1000)]}
    connection = RecordingConnection()
    access().apply(SimpleNamespace(connection=lambda: connection), desired, BASE, full=True)
    assert sum(s.startswith("GRANT SELECT") for s in connection.changes()) == 1000
    assert connection.round_trips < 15


def test_postgresql_full_apply_refuses_a_managed_role_that_owns_objects():
    import pytest

    from metatables.api.backend.backends.contracts import SQLExecutionError

    roles, state = matching(BASE)
    with pytest.raises(SQLExecutionError) as failure:
        apply(BASE, BASE, full=True, roles=roles, state=[*state, state_row("owner", "ns_r")])
    assert failure.value.code == "sql_principal_permission_drift"
