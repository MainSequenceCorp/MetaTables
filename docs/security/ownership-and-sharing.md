# Ownership, roles, and inheritance

## Creating gives ownership

Any person can create a namespace whose name is free; they are granted `owner` on
it. A person who creates or registers a table outside any namespace is granted
`owner` on that table. A table created in a namespace gets no binding of its own:
the namespace's roles cover it, so it never depends on the identity that created it.

`owner` decides who has access. An owner can grant any role on their namespace or
table to people and Teams of people, and to the branches whose workloads need it,
change it, or revoke it ([Teams for people, branches for workloads](#teams-for-people-branches-for-workloads)). Several
principals can be owners. `created_by_user_uid` records who created a table and
grants nothing. Organization admins hold every action on every object, so a
namespace or table never ends up without someone who can manage it.

Registering a table into a namespace that does not exist creates it. A person who does
so owns it. When a workload creates it, the workload's code repository branch **owns**
it: every workload of that branch holds `editor` on it, a recreated or renamed Job
included, and no binding names the Job's own User
([ADR 0029](../adr/api/0029-roles-for-a-branchs-workloads.md)). The namespace also records
the Job as its **creating workload**: the people who manage that Job, release or Agent in
the platform manage the namespace's access, and after the workload is deleted the people
with edit on its branch still do. They can see the namespace and its bindings and grant
or revoke any role on it, `owner` included, but get no access to its tables until they
grant themselves a role. A workload with no branch, such as an external workload, gets
`editor` itself instead.

An application owns its namespace through its branch: nobody grants anything in
MetaTables for the application to deploy. The owning binding (source `owning`) is never
changed or revoked by a grant or a revoke, and a namespace has at most one owning
branch. It can be [moved to another branch](#move-a-namespace-to-another-branch). Workload Users never create tables outside a namespace, never grant roles through
the access routes and are never granted `owner`. A migration Job declares roles only for
its own branch's workloads ([Branches](#branches)). See
[Namespaces and applications](#namespaces-and-applications).

Namespaces created before branches owned them get their owner at MetaTables' own
deployment: the migration Job reads who registered each namespace's tables from the
platform and records the one branch their workloads belong to. A namespace with no such
workload, with workloads of several branches, with a workload that has no branch, or
whose creators could not be read stays unowned. The Job's output and every security
check's record list it under `namespace_owners`, with the reason.

## Roles and bindings

A **role** is a named set of actions on a namespace or table
([permission matrices](permissions.md)): `metadata_viewer`, `data_viewer`,
`data_writer`, `editor` and `owner`, each including the one before it. Every role
carries three texts, shown before it is granted: what it allows, what it can cause,
and what it does not include. `GET /access/roles/` returns them.

A **binding** grants one role to one principal on one object:

| Field | Meaning |
| --- | --- |
| `uid` | Binding identity |
| object | The namespace or table |
| `principal_kind` | `user` (a person or a workload User), `team` or `branch` |
| `principal_uid` | Platform User, Team or code repository branch UID |
| `grant_source` | `explicit` (granted by a person), `creator` (given to the object's creator), `converted` (rewritten from an older role), `declared` (a branch's role declared by its own migration) or `owning` (the branch that owns the namespace) |
| `role` | One of the five roles |
| `granted_by_user_uid` | Who granted it or last changed it |
| `created_at`, `updated_at` | When it was created or changed |

A principal holds at most one binding per object; granting another role replaces it.
There is no explicit deny. Bindings and their history live in the selected runtime
database. History records the actor, the principal, the previous and new role and the
time of every change, and survives the object's deletion. The API checks authority
when it commits a change, rather than trusting a previously enabled button.

## Effective access

MetaTables combines a caller's direct bindings, the bindings of the caller's current
platform Teams, and the bindings on every namespace the table is in. The strongest
applicable role wins. Without a matching binding there is no access. A workload
caller's Teams count for nothing: its roles come from its
[branch](#teams-for-people-branches-for-workloads).

| Bindings that apply to Bob on `prices` | Bob's role |
| --- | --- |
| None | No access |
| Direct `data_viewer` | `data_viewer` |
| Team Research `editor`, and Bob is a current member | `editor` |
| Team Research `editor`, and Bob is a workload User in it | No access |
| Direct `data_viewer` plus Team Research `data_writer` | `data_writer` |
| Namespace `metadata_viewer` plus direct `owner` | `owner` |

The platform supplies current Team membership through the SDK. MetaTables controls
the roles granted to a Team, not who belongs to it. Removing Bob from Research removes
the access that membership supplied. A direct binding to Bob can still provide access.

Organization admins hold every action, reading and writing data included. A call an
application makes for a person, such as the Analyst, carries only that person's
access, never admin status, and stays read-only.

## Granting

To grant a role on a namespace or table, the caller must:

1. hold `set_access` on it (`owner`, or an admin) and every action of the role; or
2. manage the target workload User and hold every action of the role on the object.

A non-admin grants roles only to Teams they belong to, checked with the platform when
they grant, and to people and workload Users they can find in their own platform
directory. A branch is granted by its UID, by callers who hold `set_access` or manage the
namespace's creating workload, and never `owner`. Workloads never grant or revoke roles, whatever they hold, and a Team binding gives its
workload members no role.

Anyone can revoke their own binding, and a workload's manager can lower or revoke that
workload's binding. Revoking the last owner leaves the admins.

## Teams for people, branches for workloads

One rule decides how a role is given
([issue #182](https://github.com/MainSequenceCorp/MetaTables/issues/182)):

| Who needs access | How | Who acts |
| --- | --- | --- |
| An application's own Jobs, releases and Agents | Its [branch](#branches), which owns the namespace it creates and declares its other roles (`branch_access`) | Nobody; the push does it |
| Another repository's workloads | Their branch, granted by the namespace's owner | An owner, once per Environment |
| People | A Team, or a direct binding | An owner |

**A Team binding gives a workload User no role, even when it is a member.** Team
membership is kept by people, and a workload the platform recreates gets a new User that
is in no Team. Its branch does not change, so a branch binding keeps working with nobody
acting. MetaTables cannot stop a workload User being added to a Team, since the platform
keeps Team membership; it does not count that membership, in its own checks or in the
database. `access/me/` and `explain` list each Team binding that would have applied to a
workload under `not_counted`, with the reason, so an operator can see why it has no role.

An application's workloads do not depend on a Team for its own namespace: its branch owns
it. MetaTables' deployment, and every security check record, list under `namespace_owners`
each namespace that has no owning branch
([ADR 0023](../adr/api/0023-daily-security-check.md)); only the workloads of such a
namespace can lose access when Teams stop counting.

## Workload Users

A deployed Job, FastAPI release or Agent calls MetaTables as its own workload User,
not as the person who deployed it. It gets its roles from its branch. Workload Users
change with each Environment and each recreated Job; a branch binding covers the
replacement on its first request.

A direct binding to one workload User is the exception, for a workload that must hold
a different role from the rest of its branch. It needs granting again for every
replacement:

- Search for the workload by its Job, release or Agent name, or pass its
  `workload_user_uid`. MetaTables labels a workload by its name when you can view that
  workload, otherwise by its kind and UID.
- **The person who manages a workload can grant it** any role whose actions they hold
  on the object, and lower or revoke that binding, without being an owner.
- A workload User whose workload was deleted is inactive and cannot be granted.

A workload refused for a missing role is told which branch to grant: the refusal
names `caller_branch_uid`.

### MetaTables' own workloads

The dependency between MetaTables and an application points one way
([ADR 0035](../adr/api/0035-hosted-run-logs-are-read-from-the-platform.md)):

- **An application depends on MetaTables.** Its Jobs and releases declare `reader` on
  the MetaTables branch in their own workflow file, to find and call the API.
- **MetaTables never depends on an application.** The MetaTables API, its Jobs and the
  Analyst hold no platform policy on an application's branch, Jobs or releases. Nobody
  gives them one, by hand or in a workflow file, and no MetaTables feature needs one.

So what belongs to an application in the platform, such as the logs of its Job runs,
is read with the access of whoever asks, never with the API's. See
[Who reads a hosted run's logs](../operations/run-logs.md#who-reads-a-hosted-runs-logs).

## Branches

A `branch` binding gives its role to every active workload User declared on that code
repository branch ([ADR 0029](../adr/api/0029-roles-for-a-branchs-workloads.md)). Membership
is computed on each request, as for a Team, so a renamed or recreated Job, release or
Agent of the branch has the role on its first request. It never matches a person, and an
Environment is bound to one branch, so a binding never matches another Environment's
workloads.

- **Owning.** The branch whose workload created the namespace, or the one MetaTables'
  deployment found for an older namespace, holds `editor` on it. Only
  [moving the ownership](#move-a-namespace-to-another-branch) replaces this binding; a
  declaration leaves it as it is.
- **Declared.** A migration provider's `branch_access` declares roles for its own branch
  after each finalization. Each is at most the Job's own role and never `owner`, and needs
  `tables.create` on the namespace. The next declaration replaces it. These bindings are
  `declared`.
- **Explicit.** An owner, an admin or a manager of the creating workload grants a branch
  any role but `owner` by its UID, for example another repository's workloads reading the
  namespace. A person's change makes a declared binding `explicit`, and no migration
  changes it afterwards.

Removing a `declared` binding by hand lasts until the next migration that still declares
it. Every workload of a branch gets the same role; use per-workload grants where that is
too much.

The MetaTables Analyst ([ADR 0019](../adr/agent/0019-metatables-analyst-agent.md)) is
a workload that holds no roles: it reads as the person it is answering
([ADR 0020](../adr/agent/0020-analyst-reads-as-its-requester.md)) and never writes.
Do not grant its workload User a role: everyone who can use the Analyst could then
read those tables through it.

### Move a namespace to another branch

When an application moves to another repository or git branch, its workloads are on a new
branch, and the old one still owns the namespace, also after it is deleted. Name the new
branch as the owner, once in each Environment:

```python
orders = Namespace.get_by_uid(namespace_uid)
orders.set_owning_branch(new_branch_uid)
```

Every workload of the new branch holds `editor` from its next request, and the old branch
loses its role on the namespace. Bindings of people, Teams and other branches stay. This
needs `namespaces.set_access`: an `owner`, an Organization admin or a manager of the
creating workload. When the people who managed that workload are gone, an admin moves the
namespace and grants the application's Team `owner`.

While both repositories still run, grant the new branch `editor` first and move the
ownership once the old one is retired. MetaTables cannot check a branch UID with the
platform; if it was the wrong one, move the ownership again. The Admin does not offer this
yet.

## Who you can find

Grant candidates, search and principal checks show what you can see in the platform
directory, not what the API's own identity can see:

- people and Teams under the platform's directory rules, and only the Teams you
  belong to when you are not an admin;
- the workloads you can view.

`explain` for another User counts the Teams bound on the object, or on its namespaces,
whose members you can see. Any bound Team you cannot see is listed in
`unreadable_team_uids`. For a workload User, the Team bindings it is a member of are
listed in `not_counted` and give it no role.

## Live namespace inheritance

A namespace groups tables for access. It is not a SQL schema, a migration namespace
or an updater hash namespace. A role on a namespace gives the table role of the same
name on every table currently in it, including tables added later: Team Research with
`data_viewer` on `research` can read every table in `research`.

Revoking that binding removes its contribution from every table at once. Removing
`prices` from `research` stops inheritance from `research`; adding it to another
namespace applies that namespace's roles as well. Direct table bindings stay in place.
Labels never confer access.

For example, Bob has `data_viewer` through `research` and a direct `owner` binding on
`prices`. Revoking the namespace binding does not remove Bob's ownership of `prices`.
To remove all access, every contributing binding must be revoked by someone allowed
to manage it.

## Namespaces and applications

MetaTables decides access by identity: the calling User and the Teams the platform
says it belongs to. It never asks which project, repository or migration provider a
request comes from. A namespace is an access group, and its owners decide who works
in it.

![Two applications in one Environment. The prices migration Job and API are declared on the branch of repository prices, which holds editor on namespace prices. The trading migration Job and API are declared on the branch of repository trading, which holds editor on namespace trading and data_viewer on namespace prices. Creating a table in a namespace and reading or writing a table are enforced; which project uses which namespace is not.](../assets/diagrams/namespace-access.svg)

[Open the full-size diagram](../assets/diagrams/namespace-access.svg).

The Admin draws this live for any namespace you can see, on its **Access map** tab:
users and workloads, their Teams, the roles on the namespace and its tables, and
optionally the foreign keys and updater inputs that link its tables to others. It
reads `GET /namespaces/{uid}/access-map/`, which returns only what you could already
see.

What MetaTables enforces:

- **Creating a table in a namespace** needs `tables.create` on it (`editor` or
  `owner`). A missing namespace is created by the registration. An existing one
  without that action is refused with `namespace_access_required`, naming the caller,
  the action and, when visible, the namespace's owners.
- **Reading or writing a table** needs `tables.get_data` or `tables.update_data`
  through a role on the table or its namespace. The API checks it, and the database
  enforces it through the caller's own role
  ([ADR 0007](../adr/api/0007-database-enforced-table-access.md)).
- **A table created in a namespace gets no binding of its own.**

What it does not enforce: which project's tables go in which namespace. A project may
use several namespaces, share one with another project, or, for a person, create
tables without a namespace.

### Recommended: one namespace per application

1. Pushing the workflow file creates the workload Users.
2. The first deployment's migration Job registers its tables in `crm`, which creates
   the namespace, owned by the Job's branch.
3. The provider's `branch_access` gives the application's other workloads their roles,
   in every Environment and after any rename.
4. A person who manages the Job grants `owner` to themselves or to a Team they belong to.

This needs no Organization admin and no namespace created by hand. Without
`branch_access`, a person grants each workload User again whenever a workload User
changes. Another application gets read access through one `data_viewer` binding for
its branch on the namespace; revoking it removes access to every table at once. See
[Migrate in the deployment workflow](../client/deploy-application-migrations.md#give-the-job-access).

## Share some of an application's tables

A table is in exactly one namespace, which is its schema in the database
([ADR 0042](../adr/api/0042-a-namespace-is-a-database-schema.md)). To share only some tables of
an application, put them in a namespace of their own:

```text
namespace my_provider                namespace my_provider_market_data
  orders  positions                    bars  quotes

branch my-provider: editor           branch my-provider: editor
                                     Team research: data_viewer
```

Team research reads `bars` and `quotes` and nothing else. A market-data table added
later is covered as soon as its migration runs.

```python
class ProviderBase(PlatformManagedMetaTable):
    __abstract__ = True
    __metatable_namespace__ = "my_provider"

class MarketData(ProviderBase):
    __abstract__ = True
    __metatable_namespace__ = "my_provider_market_data"

class Bars(MarketData, Base): ...          # my_provider_market_data.bars
class Orders(ProviderBase, Base): ...      # my_provider.orders
```

One provider migrates both, and foreign keys between them work. The application's migration
creates a missing namespace, whose branch then owns it.

What to know:

- **For a few tables that do not belong together**, grant a role on each table instead.
- **Moving a table that exists** to another namespace changes its name in SQL, so it is a
  migration, and it is another table to the catalog: roles and labels set by hand on the old one
  do not move. See
  [Put tables in a namespace](../client/define-and-migrate-tables.md#put-tables-in-a-namespace).

## The Access panels

Every namespace and table has an **Access** panel. It lists each binding with its
role, its texts, its source (direct, Team, namespace, admin), who granted it and when.
A namespace's panel also names its creating workload; if you manage it, your access
shows the source `manager`.
Owners grant, change and revoke roles there; granting shows the role's texts before it
is confirmed. **Explain** shows why a chosen User can or cannot do an action, and
**access history** shows past changes. Buttons follow the caller's allowed actions
from `access/me/`.

## Python client

```python
from metatables import MetaTable, Namespace

crm = Namespace.create("crm")                       # you become its owner
crm.grant_role(migration_job_user_uid, "editor")
crm.grant_role(team_uid, "data_viewer", principal_kind="team")

prices = MetaTable.get(namespace="crm", physical_table_name="prices")
prices.get_access()                                 # bindings, inherited ones, revision
prices.allowed_actions()                            # e.g. ["tables.get", "tables.get_data"]
prices.explain("tables.update_data", user_uid=bob_uid)
prices.revoke_role(bob_uid)
```

Supply platform UUIDs for Users and Teams. These methods also work on
`TimeIndexMetaTable`. A failed revision check is not retried silently: reload access
and review intervening changes.

## HTTP interface

| Endpoint | Authority |
| --- | --- |
| `GET /access/roles/` | Any caller |
| `POST /namespaces/` | Any person (`namespaces.create`); never a workload |
| `GET /meta-tables/{uid}/access/`, `GET /namespaces/{uid}/access/` | `get_access` on the object, or a manager of the namespace's creating workload |
| `POST /meta-tables/{uid}/access/changes/`, `POST /namespaces/{uid}/access/changes/` | `set_access`, a manager of the namespace's creating workload, or a workload's manager for that workload; never a workload |
| `POST /namespaces/{uid}/access/owning-branch/` | `namespaces.set_access`, or a manager of the namespace's creating workload; never a workload |
| `POST /namespaces/branch-access/` | A workload with a branch, for its own branch only: `tables.create` on each namespace, roles up to its own, never `owner` |
| `GET .../access/me/` | Any caller who can see the object |
| `GET .../access/explain/?action=...&user_uid=...` | Yourself: anyone who can see the object; another User: `get_access` |
| `GET /meta-tables/{uid}/access-history/` | `tables.get_access` |
| `GET /security/principals/?search=` | Any caller; searches the caller's own platform directory |
| `GET /security/resources/`, `GET /security/access-history/?kind=...&uid=...` | Organization admin |

`access/changes/` takes the `revision` from `access/` plus lists of `grant`
(`principal_kind`, `principal_uid`, `role`) and `revoke` (`principal_kind`,
`principal_uid`), applied together. It returns the new access document.
`access/owning-branch/` takes the `revision` and the `branch_uid` of the new owner, and
returns the same document.
