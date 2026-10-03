"""Write grants follow foreign-key actions, which databases run as the table owner."""

from metatables.api.backend.backends.access import restrict_cascading_writes

ROLES = {"login_a": {"login": "a"}, "login_b": {"login": "b"}, "team": {"login": None}}
MEMBERSHIPS = [("login_a", "team"), ("login_b", "team")]


def writable(privileges, cascades):
    kept = restrict_cascading_writes(ROLES, MEMBERSHIPS, privileges, cascades)
    return {(name, table) for name, _, table, allowed in kept if allowed}


def test_unregistered_target_revokes_parent_write():
    privileges = {("team", "s", "parent", True)}
    assert writable(privileges, {("s", "parent"): {("s", "child")}}) == set()


def test_target_write_from_another_role_counts():
    privileges = {("team", "s", "parent", True), ("login_a", "s", "child", True)}
    cascades = {("s", "parent"): {("s", "child")}}
    # login_b also reaches the team grant but cannot write the child.
    assert writable(privileges, cascades) == {("login_a", "child")}
    privileges.add(("login_b", "s", "child", True))
    assert writable(privileges, cascades) == {
        ("team", "parent"),
        ("login_a", "child"),
        ("login_b", "child"),
    }


def test_revocation_propagates_through_chains():
    privileges = {
        ("team", "s", "a", True),
        ("team", "s", "b", True),
        ("team", "s", "c", True),
    }
    cascades = {("s", "a"): {("s", "b")}, ("s", "b"): {("s", "c")}, ("s", "c"): {("s", "x")}}
    assert writable(privileges, cascades) == set()
    assert writable(privileges, {("s", "a"): {("s", "b")}, ("s", "b"): {("s", "c")}}) == {
        ("team", "a"),
        ("team", "b"),
        ("team", "c"),
    }


def test_self_reference_and_reads_are_unaffected():
    privileges = {("team", "s", "tree", True), ("team", "s", "other", False)}
    assert writable(privileges, {("s", "tree"): {("s", "tree")}}) == {("team", "tree")}
