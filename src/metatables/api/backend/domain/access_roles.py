"""Actions and roles for namespaces and tables (ADR 0024).

Roles are nested: each includes every action of the roles before it. A namespace
role gives the table role of the same name on every table in the namespace, so one
binding per principal and object is enough, and the strongest one is its access.
The API checks actions, never role names.
"""

from __future__ import annotations

from dataclasses import dataclass

ROLES = ("metadata_viewer", "data_viewer", "data_writer", "editor", "owner")
ROLE_RANK = {role: rank for rank, role in enumerate(ROLES)}
# Workload Users are never granted owner; Teams and people are.
OWNER_ROLE = "owner"

# The weakest role that includes each action, per object kind.
TABLE_ACTIONS = {
    "tables.get": "metadata_viewer",
    "tables.get_data": "data_viewer",
    "tables.update_data": "data_writer",
    "tables.update": "editor",
    "tables.migrate": "editor",
    "tables.operate_updaters": "editor",
    "tables.delete": "editor",
    "tables.get_access": "editor",
    "tables.set_access": "owner",
}
NAMESPACE_ACTIONS = {
    "namespaces.get": "metadata_viewer",
    "namespaces.update": "editor",
    "tables.create": "editor",
    "namespaces.get_access": "editor",
    "namespaces.set_access": "owner",
}
# The people who manage the workload that created a namespace hold these on it: they
# manage its access, with no role and no access to its tables.
CREATOR_MANAGER_ACTIONS = ("namespaces.get", "namespaces.get_access", "namespaces.set_access")
# Held by every person (implicit member) or by admins, on this MetaTables instance.
MEMBER_ACTIONS = ("namespaces.create", "tables.create")
ADMIN_ACTIONS = ("metatables.administer",)

ACTION_LEVELS = {
    "tables.get": "read", "tables.get_data": "use", "tables.update_data": "write",
    "tables.update": "write", "tables.migrate": "write", "tables.operate_updaters": "write",
    "tables.delete": "write", "tables.get_access": "permissions", "tables.set_access": "permissions",
    "namespaces.get": "read", "namespaces.update": "write", "tables.create": "write",
    "namespaces.get_access": "permissions", "namespaces.set_access": "permissions",
    "namespaces.create": "write", "metatables.administer": "write",
}
ACTION_COVERS = {
    "tables.get": "metadata, schema, contract, lineage, search results, impact preview",
    "tables.get_data": "read rows, SQL that reads it, preview, export, statistics",
    "tables.update_data": "insert, update, upsert and delete rows, SQL that changes them, time-index delete-after-date",
    "tables.update": "descriptions, labels, column metadata, configuration, compression and retention, adding it to a namespace",
    "tables.migrate": "the migration connection and finalizing its managed contract",
    "tables.operate_updaters": "register, configure and run its updaters, and its dependencies",
    "tables.delete": "delete its managed storage or unregister it, and the confirmed cascade delete",
    "tables.get_access": "see who has access and the access history",
    "tables.set_access": "grant and revoke roles",
    "namespaces.get": "see the namespace, its description and its access map",
    "namespaces.update": "rename it and change its description",
    "tables.create": "create or register a table in it, add a table to it and remove one from it",
    "namespaces.get_access": "see who holds which role on it",
    "namespaces.set_access": "grant and revoke roles on it",
    "namespaces.create": "create a namespace whose name is free",
    "metatables.administer": "DataSources, runtime selection, Settings, local system migrations, the security check, "
                             "local database reset, discovery and import of external tables",
}


@dataclass(frozen=True)
class RoleText:
    summary: str
    impact: str
    not_included: str


TABLE_TEXTS = {
    "metadata_viewer": RoleText(
        "See this table's description, schema and lineage.",
        "Shows its column names and descriptions.",
        "Reading rows; changing anything."),
    "data_viewer": RoleText(
        "Read and query this table's rows.",
        "Rows read can be copied out and kept after access is removed.",
        "Changing rows or the table."),
    "data_writer": RoleText(
        "Insert, update and delete this table's rows.",
        "Deletes and overwrites can't be undone by MetaTables. Foreign-key actions of tables "
        "that reference it apply to their rows.",
        "Changing the schema or configuration, deleting the table, deciding access."),
    "editor": RoleText(
        "Change, migrate, operate and delete this table, and see who has access.",
        "A migration can drop columns and their data; deleting removes the table for everyone who uses it.",
        "Deciding who has access."),
    "owner": RoleText(
        "Everything on this table, including deciding who has access.",
        "The owner decides who can read, change and delete it.",
        "Nothing on this table."),
}
NAMESPACE_TEXTS = {
    "metadata_viewer": RoleText(
        "See this namespace and the descriptions and schemas of its tables.",
        "Shows table and column names and descriptions, which can reveal what data exists.",
        "Reading rows; changing anything."),
    "data_viewer": RoleText(
        "Read the data of every table in this namespace.",
        "Covers tables added later. Rows read can be copied out and kept after access is removed.",
        "Changing rows, tables or access."),
    "data_writer": RoleText(
        "Insert, update and delete rows in every table in this namespace.",
        "Covers tables added later. Deleted or overwritten rows can't be restored by MetaTables.",
        "Creating tables, changing schemas, deleting tables, deciding access."),
    "editor": RoleText(
        "Create tables in this namespace, and change, migrate, operate and delete every table in it.",
        "Covers tables added later. A migration or a delete can remove columns, rows or whole tables "
        "for everyone who uses them.",
        "Deciding who has access."),
    "owner": RoleText(
        "Everything on this namespace and its tables, including deciding who has access.",
        "Anyone you give access to reaches every current and future table in the namespace, at the "
        "level you choose.",
        "Nothing in this namespace."),
}
INSTANCE_ROLES = {
    "member": ("Every person the platform admits to this MetaTables; not workload Users.", MEMBER_ACTIONS, RoleText(
        "Create namespaces and tables in this MetaTables.",
        "You become the owner of what you create and decide who can use it.",
        "Access to namespaces and tables other people created; administration.")),
    "administrator": ("Admins, as the platform reports admin status on each request.", ("*",), RoleText(
        "Do everything in this MetaTables.",
        "Includes reading and changing every table's data, deleting any table and changing anyone's access.",
        "Nothing. A call an application makes on an admin's behalf does not carry it.")),
}


def _actions(kind: str) -> dict[str, str]:
    if kind == "table":
        return TABLE_ACTIONS
    if kind == "namespace":
        return NAMESPACE_ACTIONS
    raise ValueError(f"Unknown object kind {kind!r}")


def roles_allowing(kind: str, action: str) -> tuple[str, ...]:
    """The roles on an object of ``kind`` that include ``action``."""
    try:
        weakest = _actions(kind)[action]
    except KeyError:
        raise ValueError(f"{action!r} is not an action on a {kind}") from None
    return ROLES[ROLE_RANK[weakest]:]


def role_actions(kind: str, role: str) -> tuple[str, ...]:
    rank = ROLE_RANK[role]
    return tuple(action for action, weakest in _actions(kind).items() if ROLE_RANK[weakest] <= rank)


def allows(kind: str, role: str | None, action: str) -> bool:
    return role is not None and role in roles_allowing(kind, action)


def strongest(roles) -> str | None:
    present = [role for role in roles if role in ROLE_RANK]
    return max(present, key=ROLE_RANK.__getitem__) if present else None


def catalog() -> dict:
    """Object types, actions, roles and their texts, as ``GET /access/roles/`` returns them."""
    def action_rows(names):
        return [{"action": name, "level": ACTION_LEVELS[name], "covers": ACTION_COVERS[name]} for name in names]

    def object_roles(kind, texts):
        return [{"role": role, "actions": list(role_actions(kind, role)),
                 "principals": ["user", "team"] if role == OWNER_ROLE else ["user", "workload", "team", "branch"],
                 **vars(texts[role])} for role in ROLES]

    return {
        "metatables": {
            "actions": action_rows((*MEMBER_ACTIONS, *ADMIN_ACTIONS)),
            "roles": [{"role": name, "holder": holder, "actions": list(actions), "implicit": True, **vars(text)}
                      for name, (holder, actions, text) in INSTANCE_ROLES.items()],
        },
        "namespaces": {"actions": action_rows(NAMESPACE_ACTIONS), "roles": object_roles("namespace", NAMESPACE_TEXTS),
                       "inheritance": "A namespace role gives the table role of the same name on every table in it.",
                       "creator_managers": {
                           "holder": "The people who manage the workload whose registration created the namespace.",
                           "actions": list(CREATOR_MANAGER_ACTIONS),
                           "summary": "Decide who has access to the namespace, including granting owner to "
                                      "people and Teams. No access to its tables."}},
        "tables": {"actions": action_rows(TABLE_ACTIONS), "roles": object_roles("table", TABLE_TEXTS)},
    }
