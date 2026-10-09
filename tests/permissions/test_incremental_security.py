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
    """Answers the catalog queries apply makes and records every statement."""

    def __init__(self):
        self.statements = []
        self.engine = SimpleNamespace(hide_parameters=False)

    def exec_driver_sql(self, statement):
        self.statements.append(statement)
        if statement == "SELECT current_database()":
            return Result("metatables")
        return Result(rows=[])

    def execute(self, statement, parameters=None):
        sql = str(statement)
        self.statements.append(sql)
        if "rolsuper OR" in sql:
            return Result(False)
        if sql.startswith(("SELECT 1 FROM pg_roles", "SELECT to_reg")):
            return Result(True)
        return Result(rows=[])

    def changes(self):
        return [s for s in self.statements if s.startswith(("GRANT", "REVOKE", "CREATE", "ALTER"))]


SOURCE_UID = uuid4()


def access():
    source = SimpleNamespace(uid=SOURCE_UID, class_type="postgresql",
                             connection=SimpleNamespace(password="test-only", default_schema="public"))
    return PostgreSQLAccess(SimpleNamespace(source=source))


def apply(previous, desired, *, full):
    connection = RecordingConnection()
    access().apply(SimpleNamespace(connection=lambda: connection), desired, previous, full=full)
    return connection.changes()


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


def test_postgresql_full_apply_still_rebuilds_every_role():
    statements = apply(BASE, BASE, full=True)
    for name in ("login_a", "user_a", "ns_r"):
        assert f'REVOKE ALL ON DATABASE "metatables" FROM "{name}"' in statements
    assert 'GRANT SELECT ON TABLE "public"."prices" TO "ns_r"' in statements
    assert 'GRANT "user_a" TO "login_a"' in statements
