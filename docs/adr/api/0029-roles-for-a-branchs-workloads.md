# ADR 0029: Roles for a branch's workloads

> Amendment (2026-12-19, [#182](https://github.com/MainSequenceCorp/MetaTables/issues/182)): the branch is the one way a workload gets its roles.
> **Teams are for people and branches are for workloads.** An application's own Jobs,
> releases and Agents get their roles from the declaration of section 3. Another
> repository's workloads get theirs from a grant to their branch (section 5). A workload
> User is not put in a Team to get table access. A direct binding to one workload User
> remains only for a workload that must hold a different role from its branch. Refusals
> tell a workload caller to have its branch granted and give the branch UID. A Team
> binding gives a workload caller no role: in the catalog's checks, in `access/me` and
> `explain`, and in the database, where a workload's login is never a member of a Team's
> role (section 6). `access/me` and `explain` list each Team binding that would have applied
> to a workload under `not_counted`, with the reason. MetaTables cannot refuse a workload
> User being added to a Team: the platform keeps Team membership, and MetaTables only stops
> counting it. Granting a Team stays as it is. The Admin finds a branch by its repository
> or git branch name, grants it a role and shows it by name.

> Amended 2026-12-19 for [#182](https://github.com/MainSequenceCorp/MetaTables/issues/182):
> **an application owns its namespace through its branch.** An application's own CI/CD must
> be enough: nobody grants anything in MetaTables for it to deploy. A namespace created by
> a workload with a branch is owned by that branch: a `branch` binding with source
> `owning` and role `editor`, and no binding for the Job's User, which the platform replaces
> whenever it recreates the Job (section 3a). The owning branch's migration Job can therefore
> always declare. Namespaces created earlier get their owner at MetaTables' own deployment,
> from the platform's record of who registered their tables (section 3b); those that do not
> resolve to one branch stay unowned and are reported. The people who manage the creating
> workload keep managing the namespace's access, also after that workload is deleted
> (section 3c). Sharing with another application is unchanged: an owner grants that
> application's branch. An application declaring its consumers or its owning Team by name
> is not part of this decision: what a migration Job can resolve on the platform for other
> repositories' branches and for Teams has not been verified.

> Amended 2027-01-02 for [#190](https://github.com/MainSequenceCorp/MetaTables/issues/190):
> **a namespace's ownership can be moved to another branch.** An application that moves to
> another repository has a new branch, and its old one may be deleted. Until now the old
> branch stayed the owner for good. The people who decide the namespace's access now name
> the branch that owns it from then on (section 3d).

Status: Accepted.

Implementation status: implemented in the API, the Python client and the client skills. The
platform change it depends on (section 2) has shipped. The Admin names and grants branches and
shows a binding's source. Non-container tests pass; the container matrix has
not been run for this change.

Owner: MetaTables API, with client and Admin consumers.

Related decisions: [ADR 0024](0024-namespace-and-table-access-roles.md) (roles on
namespaces and tables, amended here), [ADR 0028](0028-tables-in-several-namespaces.md)
(declared namespace memberships), [ADR 0007](0007-database-enforced-table-access.md)
(database roles enforce table access) and [ADR 0002](0002-application-administration-and-table-ownership.md)
(workload Users as principals). Platform: ADR-0048 (workload principals) and ADR-0053
(declared workflow access).

## Context

Every Job, FastAPI release and Agent calls MetaTables as its own workload User. A role
binding names one principal UID. A recreated workload gets a new User, and nothing
carries its roles over. A workload never grants or revokes a role (ADR 0024), so after
each first deployment in an Environment, and after each recreation, a person must grant
the new workload Users their roles again. A Team helps only partly. A person still grants
the Team once per Environment, and a workload cannot add itself or another workload to a
Team.

This has already broken a Production application. A commit renamed two Job keys in the
workflow file. The platform deleted both Jobs and created new ones with new workload
Users. Those Users held no role on the application's namespace, so the Jobs could not see
its version table. They read the applied revision as "none" and skipped every run while
reporting success. A namespace owner restored the roles by hand.

Applications want a push to set up its own workloads' access, in every Environment and
after any rename, with no person involved.

## Decision

### 1. The model

A **branch** becomes a principal, next to a user and a Team. A binding to a branch
gives its role to every active workload User declared on that code repository branch.
It never matches a person.

```text
namespace orders
  user   Ana               owner        explicit
  team   finance           data_viewer  explicit
  branch orders-service    editor       declared   <- every workload of that branch
```

Branch membership is computed on each request, as Team membership is. Nothing is stored
per workload:

- A renamed or recreated Job is on the same branch, so its first request has the role.
- A deactivated workload is not admitted, so it has nothing.
- Nothing has to be revoked when a workload goes away.

The branch is only a principal. Namespaces stay access groups owned by people and Teams,
and they are not tied to repositories. Any branch can hold roles on any namespace, and
code still places tables in any namespace it has `tables.create` on.

An Environment is bound to one git branch, so a branch UID names one repository in one
Environment. A binding in one Environment's MetaTables never matches a workload of
another Environment.

### 2. The caller's branch

MetaTables reads the caller's branch from its platform User row, the same row it already
reads to tell a workload from a person, and keeps the answer for a day: a User's identity
type and branch never change. A person has no branch. A row without the field gives no
branch, so the caller matches no branch binding. A failed read fails the request; it is
never read as "no branch".

The row is read only when it can matter. Access checks ask for the branch only while some
binding in the catalog names a branch; the set of branches named is cached like the Teams
named, so another pod sees a new branch binding within a minute and the pod that wrote it
at once. A declaration (section 3) always reads the branch.

This needed one platform change, which names nothing about MetaTables. The platform added
`code_repository_branch_uid` and `code_repository_uid` to the workload fields of a User's
representation, next to `job_uid`, shown to every member of the Organization. The SDK's
`User` model does not declare them yet, so MetaTables reads User rows through a subclass
that does.

### 3. Declaring access in the application

The migration provider declares a role per namespace for its own branch:

```python
build_metatable_migration_provider(
    ...,
    branch_access={
        "orders": "editor",
        "orders-reporting": "editor",
    },
)
```

Every way of making a provider takes the same mapping and checks it the same way, before
anything is sent: `AlembicMetaTableMigration`, `build_metatable_migration_provider`, which
the scaffold writes, and `metatables migrations scaffold --branch-access NAMESPACE=ROLE`.
Names are read as the API reads them, trimmed and case-folded. A test fails when a
provider option is missing from the builder, and another when the client's declarable
roles differ from the API's (issue #119: 0.1.69 shipped a builder without the option).

Each `upgrade` and `downgrade` already finalizes the catalog (ADR 0028). After a successful
finalization the provider sends this declaration to `POST /namespaces/branch-access/`
(`Namespace.declare_branch_access`). For each named namespace, the API writes a `declared`
binding for the **caller's own branch**:

- The request never names a branch. The API uses the branch from the caller's admission.
- The declaring caller must be a workload with a branch, and must hold `tables.create`
  on the namespace.
- Each role is at most the caller's own role on the namespace, and never `owner`. So
  every role is `editor` or below.
- A namespace that the next finalization no longer declares loses its `declared` branch
  binding. A changed role replaces the binding.
- If the branch already holds an `explicit` binding on that namespace, finalization
  leaves it unchanged and its answer says so. One principal holds one binding per object.
- A caller that is not a workload with a branch, such as a developer migrating locally,
  changes nothing and gets `applied: false`. The migration continues.
- Each namespace answers on its own. If any is refused, the provider raises
  `BranchAccessRefused` after finalization, so the migration Job fails visibly instead of
  leaving the branch's other workloads refused.

The declaration is the branch's whole set. A repository with several migration providers
gives each the same `branch_access`, for example from one shared constant. The migration
Job runs every provider in one process, so the client enforces this: a provider whose
mapping differs from one another provider already sent from the process raises
`BranchAccessConflict` before sending, instead of removing that provider's namespaces.
Two Jobs of one branch that each run different providers are not checked; one migration
Job per repository is the documented layout.

Declarations are per namespace only. A narrower set of tables is a namespace of its own,
as ADR 0028 describes.

The migration Job gets `tables.create` from its branch's ownership of the namespace
(section 3a). On another application's namespace it has only what an owner shared with its
branch.

### 3a. The owning branch

A namespace has at most one owning branch, recorded as a `branch` binding with source
`owning` and role `editor`. Because it is an ordinary branch binding, the evaluator, the
database plan (ADR 0007), `access/me`, `explain` and the access map treat it like any other;
only who may change it differs. Nothing but ownership writes, changes or removes it: a grant
or a revoke answers 409, only a move replaces it (section 3d), and a declaration that names the branch's own namespace
answers `owned` and leaves it as it is. Registering a table into a free name as a workload
with a branch creates the namespace with this binding and none for the Job's User. A
workload with no branch, such as an external workload, gets `editor` itself, as before. A
separate column was rejected: it would add a case to the evaluator, the plan and the
explanations, which the binding reuses unchanged.

### 3b. Owners of existing namespaces

MetaTables' own migration Job, after the system migrations and before the deployment's
security step, looks at each namespace without an owning branch. It takes the distinct
`created_by_user_uid` of its tables, and its creating workload, and reads each User from
the platform by UID as the Job. That read answers any workload of the Organization, also
for an inactive workload User, whose row keeps its branch; the list route answers workload
callers nothing. It keeps the workloads that have a branch and ignores people. The Job cannot
see people, so the platform answers "not found" for one; since every workload User of the
Organization resolves by UID, "not found" is read as a person, never as a failed read. Exactly one
branch becomes the owner. Otherwise the namespace is left as it is and reported in the
Job's output under `namespace_owners`, with the reason `several_branches`,
`workloads_without_branch`, `no_workload` or `platform_read_failed`. A failed read fails
that namespace only and is never read as "no branch". A resolved namespace is not read
again, so a deployment changes nothing once every namespace is resolved. The daily
security check (ADR 0023) runs the same reading without recording anything and keeps the
report on its record. A Job declared on the branch before this change keeps its other
bindings. A `declared` or `explicit` binding the branch already had on the namespace
becomes the owning one.

### 3c. Managing the access of an owned namespace

`created_by_workload_uid` stays: the people who manage the creating workload manage the
namespace's access (ADR 0024). The platform keeps that management after the workload is
deleted: people with edit on the branch it was declared on still manage its User. Its list
read returns only workloads the caller can view, which a deleted one no longer is, so
MetaTables reads the rest by UID, where the platform answers `managed_by_caller`.

### 3d. Moving the ownership

`POST /namespaces/{uid}/access/owning-branch/` (`Namespace.set_owning_branch`) names the
branch that owns the namespace from then on. In one transaction the branch that owned it
loses its binding, and the named branch gets the `owning` one in place of any binding it
had there. A namespace with no owner (section 3b) gets one the same way.

- It needs `namespaces.set_access`: an `owner`, an admin, or a manager of the creating
  workload. Workloads are refused, those of the owning branch included. Every one of these
  callers can already grant another branch `editor`.
- It takes the access `revision` the caller read, like every change of access.
- The history records both branches with the reason `ownership_moved`.
- Nothing moves by itself. The API cannot read branches from the platform, and a failed
  read must never cost an application its namespace.
- There is no release without a new owner: the next deployment would read the old branch
  again from who registered the tables (section 3b).
- The branch UID is taken as given, as in a grant (section 5). Moving the ownership again
  corrects a wrong one.
- `created_by_workload_uid` does not change. Where nobody manages that workload any longer,
  an admin moves the ownership and grants the application's people `owner`.

### 4. Why a workload may do this

Anyone who can push to a branch already runs any code they like as that branch's
migration Job, and the Job holds the role it declares from. Giving the same branch's
other workloads that role, or less, gives nobody access they lack today. This is the
platform's own rule for pushes with no resolved person: they grant only inside the
branch's own reach.

Giving access to anyone outside the branch is sharing, and sharing stays with people.

### 5. Granting a branch by hand

Owners and admins may grant a branch any role except `owner` through the ordinary access
routes, by its UID. The managers of a namespace's creating workload may as well (ADR 0024
rule 3). Such a binding is `explicit`, and no finalization changes it.

This covers a workload in another repository. For example, the owner of
`orders-reporting` grants the `billing-service` repository's branch `data_viewer` once in
each Environment. The billing workloads then keep that role through every rename and
redeploy, and the billing code declares nothing about orders.

### 6. Catalog and database

- `namespace_grant` and `meta_table_grant` accept `principal_kind = 'branch'`, and
  `principal_uid` holds the branch UID.
- Both tables gain the `source` column that ADR 0024 already describes: `explicit`,
  `creator`, `converted` or `declared`. Existing rows become `explicit`.
- The evaluator's principal match gains one case: a branch binding matches when its UID
  is the caller's branch. Checks, list filters, `access/me` and `explain` all use that
  one evaluator.
- In the database, a branch has a group role like a Team's. The caller's login role is a
  member of its branch's role, and a workload's login is a member of no Team's role (#182).
  SQL admission stores no Team for a workload caller, and the plan gives no Team
  membership to a login whose row has a branch, so the daily security check also removes
  memberships stored before the change. A workload with no branch keeps a stored Team list
  until its next admission, which clears it; its login role is used only through
  admission. SQL admission stores the branch on the caller's
  `sql_principal` row once it is known and never clears it, since a workload's branch
  never changes; a pod that has not yet seen a branch binding therefore cannot take the
  membership away. The daily security check (ADR 0023) rebuilds memberships from those rows.
- Bindings created by registration (a namespace's or table's creator) are `creator`. A
  person's change through the access routes makes a binding `explicit`, including a
  `declared` one.

### 7. Skills and documentation

This decision is not done until the guides and skills that tell applications how to deploy
teach `branch_access` as the default. They also have to explain the failure it prevents,
with the example below.

**The example.** An `orders` repository deploys three workloads from one workflow file:
the migration Job `migrate-orders`, the FastAPI `orders-api` and the Job `nightly-settlement`.
The API and the settlement Job read and write the tables of namespace `orders`.

*Without branch access (ADR 0024 today):*

```text
first deploy in an Environment
  migrate-orders registers its tables -> creates namespace orders, gets editor
  orders-api, nightly-settlement      -> refused until a person grants them roles
  a person who manages migrate-orders -> grants both, in this Environment

later: nightly-settlement is renamed settlement in the workflow file
  the platform creates a new Job with a new workload User -> no role
  settlement cannot see its tables. A Job that reads "no table" as "nothing to do"
  reports success and does nothing, until someone notices and grants again
```

Every new Environment and every rename needs a person. The broken state looks like success.

*With branch access:*

```python
# orders/migrations/__init__.py, the provider the scaffold wrote
migration = build_metatable_migration_provider(..., branch_access={"orders": "editor"})
```

```text
first deploy in an Environment
  migrate-orders registers its tables -> creates namespace orders, gets editor
  finalization declares                -> branch orders-service: editor on orders
  orders-api, nightly-settlement       -> have editor on their first request

later: nightly-settlement is renamed settlement
  same branch -> settlement has editor on its first request, nobody acts
```

A billing repository that reads `orders-reporting` gets one hand grant from that
namespace's owner, to its branch, in each Environment (section 5). After that, its renames
and redeployments need nothing.

**What changes.** These sources are edited in this repository. The bundle that
`metatables copy-metatables-skills` ships to applications is built from them.

| Source | Change |
| --- | --- |
| `src/metatables/_client_skills/metatables-migrations/SKILL.md` | Step 4 ("Grant the other workloads") declares `branch_access` in the provider. Keep hand grants for people, for other repositories and for an application that wants different roles per workload. Add the rename failure: the symptom, how to check it with `explain`, and the fix. |
| `src/metatables/_client_skills/metatables-time-index-table-updates/SKILL.md` | A producer Job gets `editor` on its output namespace through its branch. It no longer waits for a grant. |
| `src/metatables/_client_skills/metatables-meta-tables/SKILL.md` | The access section lists `branch` as a principal kind, and `grant_role` to another repository's branch by UID. |
| `docs/client/deploy-application-migrations.md` | The deployment steps use `branch_access`. Add the example above with both versions. |
| `docs/security/ownership-and-sharing.md` | Principals include branches. "Workload Users" explains branch bindings, `declared` against `explicit`, and why a rename keeps access. |
| `docs/security/permissions.md` | Principals: every role except `owner` can be granted to a branch. Workloads change only their own branch's `declared` bindings. |
| `docs/concepts/permissions-namespaces-labels.md` | A namespace's bindings can name a branch. This does not tie the namespace to that repository. |
| Generated role catalog (`GET /access/roles/`) and its documentation | `branch` appears in each role's principals, except `owner`. |

The guides say plainly when not to rely on branch access: when one workload of a branch
must not get another's role. Branch access gives every workload of the branch the same
role (see Consequences).

## Consequences

- A push gives its own workloads their roles in every Environment, with no person
  involved, once its migration Job holds `editor`. A rename or recreation needs nothing.
- Every workload of a branch gets the same role on a namespace. Least privilege inside
  one branch is gone: a FastAPI on the migration Job's branch can migrate the tables it
  writes. This is not a security boundary, because the branch's pushers control every one
  of those workloads. Applications that want it keep their workloads on separate
  branches, or use explicit grants and declare nothing.
- ADR 0024's constraint becomes: a workload never grants or revokes a role through the
  access routes. Its only binding change is its own branch's `declared` bindings, made
  through finalization.
- Direct workload bindings and the creating-workload managers keep working unchanged.
  Team bindings keep working for people and give a workload caller no role (amendment of
  2026-12-19, [#182](https://github.com/MainSequenceCorp/MetaTables/issues/182)). A
  workload that held a role only through a Team loses it on the release that carries this.
  By then its application's branch owns its namespace, and MetaTables' deployment reports
  every namespace that has no owning branch (section 3b).
- An application's own namespace needs nobody: its branch owns it. A cross-repository
  role still needs a person once per Environment.
- The Admin shows branch bindings with their source and lets an owner remove them. A
  removed `declared` binding comes back at the next finalization while the code still
  declares it.

## Rejected alternatives

- **A workload grants other workload Users directly.** The binding would name a UID, and
  a rename would break it again.
- **A branch plus a workload key as the principal.** This restores least privilege
  inside a branch. It needs a further platform fact, and renaming a key would break
  access again, which is the failure described in Context.
- **A `metatables:` key in the platform workflow file.** The platform stays
  project-agnostic.
- **A repository as the principal.** Inside one Environment it means the same as a
  branch, and a branch UID already keeps Environments apart.
- **Declared roles for other repositories' branches.** This would move a sharing
  decision from owners into code.
- **Letting a workload view its own Job to learn its branch.** This contradicts platform
  ADR-0048 [48.14], and it would also expose runs, logs and invocation.

## Open questions

- **Checking a branch in the API.** The Admin reads branch names from the platform as the
  signed-in person. The MetaTables API reads the platform as the caller only for users and
  Teams, so a grant takes a branch UID, and the API cannot confirm that the branch exists or
  return its repository name. A platform read of branches as the caller would fix this.
- **Field visibility.** Whether the platform shows the two new fields to every member, as
  it shows `job_uid`, or only to callers who can view the workload.

## Verification

- A renamed workload of a branch with a `declared` binding has the role on its first
  request. A person, a workload of another branch and an inactive workload do not.
- A moved namespace belongs to the named branch: its migration Job declares and creates
  tables there, and the previous branch has no role left. A workload, an `editor` and a stale
  revision are refused, and a later deployment leaves the new owner as it is.
- Finalization writes, changes and removes only its own branch's `declared` bindings. It
  refuses `owner`, a role above the caller's own, and a namespace where the caller lacks
  `tables.create`. It leaves an `explicit` binding unchanged.
- A person's call never declares, and the access routes still refuse every workload.
- A workload User in a Team bound on a namespace gets no role from it, a person in the same
  Team does, and `access/me` and `explain` list the Team binding under `not_counted`. A
  workload's login is never a member of a Team's role, also when its stored row still
  lists one.
- In the database, a branch binding gives `SELECT` or write privileges to the workload's
  login role and none to a login role of another branch.
- The example application in section 7 deploys to a new Environment and survives a Job
  rename with no person granting anything. Its cross-repository reader needs one hand
  grant per Environment.
- A provider made directly, by the builder or by the scaffold carries `branch_access`, and
  each refuses `owner` before anything is sent or written. The builder takes every
  provider option, and the client's declarable roles equal the API's.
- A second provider of one run with a different mapping raises `BranchAccessConflict`
  and sends nothing.
- The skills and guides listed in section 7 describe `branch_access` and the branch
  principal, and the docs check passes.
