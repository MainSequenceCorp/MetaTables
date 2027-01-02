# ADR 0040: The Admin teaches MetaTables, and the API keeps the tutorial's progress

Status: Proposed (2026-12-22).

Implementation status: not started. It needs the Command Center SDK 0.5.22 guide module
(SDK ADR 020), which is not released yet.

Owner: MetaTables API, which keeps the progress and decides who may change it. The Admin
changes with it: it holds the tutorials, their anchors and their live readings, and shows
them.

Related decisions: the Admin reaches MetaTables only through this API
([MetaTablesAdmin ADR 0001](https://github.com/MainSequenceCorp/MetaTablesAdmin/blob/main/engineering/adr/0001-independent-metatables-admin.md)).
[ADR 0017](0017-hosted-request-identity.md) admits each caller.
[ADR 0013](0013-application-owned-migrations.md) and
[ADR 0014](0014-main-sequence-release-jobs-and-production-migrations.md) own the system
migrations. [ADR 0001](0001-unified-api-storage-and-local-sqlite.md) keeps local storage in
SQLite. [ADR 0024](0024-namespace-and-table-access-roles.md) defines the admin flag and
workloads. [ADR 0035](0035-hosted-run-logs-are-read-from-the-platform.md) states that
MetaTables never depends on another application for what it needs.

## Context

Command Center leads a person to MetaTables: its own tutorial ends at the step that opens
MetaTables. From there, MetaTables has to teach itself. Command Center cannot do it:

- The Admin runs in Command Center as a static site in a sandboxed iframe on its own origin.
  The host cannot see, find or highlight anything inside it.
- The platform keeps no data of an application's tutorial. An application keeps its own data
  in its own backend.

The Command Center SDK publishes the engine Command Center's own tutorials run on, for
applications to use (SDK ADR 020):

- `/guide` holds the tutorial definitions, the walkthrough over the application's own
  `data-onboarding-anchor` elements, the guide's state and step status.
- `/guide/react` draws the guide panel, the list of steps, the step card and the status mark.
- `createTutorialProgressClient` reaches the application's own backend through the transport
  the application names.
- The SDK publishes two contracts that the application's backend implements:
  `command-center.tutorial_progress@v1` and `command-center.tutorial_step_action@v1`.

Nothing in MetaTables keeps per-person interface state today.

A person who opens MetaTables for the first time meets two empty states:

- Before the bootstrap there is no runtime database, so there is nowhere to keep progress.
  - Locally, the workspace SQLite file is initialized in Settings.
  - Hosted, the deployment declares the database in `configuration.yaml` and in an
    Environment Secret that holds its URI. The migration Job prepares it before the API rolls
    out (ADR 0014). A hosted pod that cannot read its Secret does not start.
  - Until the bootstrap is `ready`, the API serves `/runtime-context/`, Settings and Data
    Sources, and answers the catalog routes with 503.
- After the bootstrap, the catalog may hold no table the person can see. A walkthrough cannot
  name a table that may not exist.

## Decision

1. **The Admin owns the tutorial.**
   - Its tutorials are `TutorialDefinition` values in the Admin's code, with their words in
     the Admin's catalog.
   - Every path names only anchors that the Admin's own components declare. It never names an
     element of Command Center or of another application.
   - This record decides how the tutorial is built in, and the steps of `getting_started`
     and their order (decisions 7 to 9). Their words are the Admin's.

2. **A step's state is read from what MetaTables holds, where it can be.**
   - A step that teaches doing something is done when the API shows it done. For example,
     "create a namespace" is done once the person can see a namespace they created.
   - The Admin reads that through the API reads it already uses (its live reading). No route
     is added to read it.
   - A step whose only result is that the person saw something is marked done at the end of
     its walkthrough (`marksDoneAtEnd`).

3. **The API keeps the progress, in its runtime database.**
   - A new system migration (`0023_tutorial_step_record`) adds one table. Each runtime
     database gets it with every other system table: the deployment Job (ADR 0014) for hosted
     databases, the local upgrade for the workspace SQLite (ADR 0001).
   - The API implements the two SDK contracts under the base path `/tutorial-progress`:

     ```http
     GET  /tutorial-progress/
     POST /tutorial-progress/steps/{step_key}/
          {"action": "mark_done" | "redo" | "turn_off" | "turn_on" | "answer",
           "scope": "organization" | "user", "answer": "<only with answer>"}
     ```

   - Both routes answer with `command-center.tutorial_progress@v1`:

     ```json
     {"steps": [{"key": "read_a_table", "scope": "user",
                 "completed_at": "2026-12-22T10:00:00Z", "completed_how": "marked",
                 "answer": null, "turned_off": false}]}
     ```

4. **The API admits the caller as on every other route, and only people use the tutorial.**
   - The person comes from ADR 0017's admission: the platform's caller assertion when hosted,
     and the developer's own session locally.
   - A request never names who it is for.
   - A workload caller gets `403 tutorial_person_only`: a tutorial is for people.

5. **Who may change a step.**
   - Any admitted person may change their own `user` steps, and turn any step off or on for
     themselves.
   - Only an Organization admin (`is_admin`, ADR 0024) may complete, redo or answer an
     `organization` step. Anyone else gets `403 tutorial_admin_required`.
   - The Admin shows those buttons only to admins.

6. **The Admin reaches the progress through its one API client** (MetaTablesAdmin ADR 0001,
   rule 5). It calls `createTutorialProgressClient({ basePath: "/tutorial-progress", send })`,
   where `send` is that client:
   - inside Command Center, `fetchFastApi` for the configured MetaTables release;
   - in local Vite development, the `/api` loopback proxy.

7. **The first step is the bootstrap, and it needs no record.**
   - The tutorial starts with `bootstrap_runtime`, an `organization` step. It is done when
     `/runtime-context/` reports the bootstrap `ready`. That is a live reading, so the step
     never has a record and the Admin never sends `mark_done` for it.
   - The tutorial's introduction, shown above this step, says briefly what MetaTables is and
     what this setup is for:
     - MetaTables is a shared data layer: one catalog of tables, each with its meaning, its
       owners and who may use it, over the database that holds the rows.
     - This setup makes MetaTables the data layer for the Organization's applications and
       agents. Applications publish and reuse tables through it. Coding agents look up
       existing tables before creating new ones, and the Analyst answers questions about them.
     - It recommends spending a few minutes on the product video (3:59), on the
       [documentation home](../../index.md) and in the README, before starting.
   - The SDK's introduction holds text and points but no link. The Admin adds a **Watch the
     overview** button to the first card's header controls (`controls`), which opens the
     video.
   - The SDK shows the introduction only above the tutorial's first step. The first time a
     person opens the tutorial, the card opens on this step even when it is already done, so
     everyone reads the introduction before moving on to step 2.
   - Locally, its walkthrough is Settings: **Check DataSource**, then **Run MetaTables
     migrations**.
   - Hosted, Settings is read-only. The walkthrough shows the declaration and the status,
     whose message names what is missing. The person creates the Environment Secret named by
     `uri_secret`, holding the database's URI, sets `runtime_database` in the API's
     `configuration.yaml` and deploys the API
     ([Operate a hosted API](../../operations/hosted-runtime.md)). The step waits until the
     status is `ready`.
   - Only an Organization admin is walked through it, as only they open Settings. Anyone else
     is told to ask one.
   - Until the bootstrap is `ready`, the Admin reads only `/runtime-context/` and shows only
     this step. It reads the progress once the status is `ready`. This is the one step shown
     before the progress is read.
   - A hosted API whose pod does not start answers nothing. The Admin then shows its
     unavailable state, with the hosted setup this step teaches.

8. **Each person creates two example tables of their own.**
   - The second step, `create_example_tables` (`user`), creates them when the person asks.
     The steps after it walk these tables, so no walkthrough depends on a table that may not
     exist.
   - The API creates them as the person, with its own table creation (`backend_managed`). No
     project, migration provider or Job is involved. A Job would need a project, and the
     tables it created would belong to that project's branch (ADR 0029), not to the person.
   - They are outside any namespace, so the person owns them (ADR 0024). Only they and the
     admins see them.
   - Both carry the label `tutorial_example`.
   - When `POST /tutorial-examples/` answers the set, the Admin sends `mark_done`, so the step
     stays done after step 8 removes the tables. Until then the set is also a live reading
     (decision 2). **Redo** clears the record, and the step offers a new set.
   - The tutorial's last step removes them with the ordinary delete. Its impact pre-flight
     (ADR 0016) shows the foreign key between them.

9. **The steps after the first two walk the person's own example tables.** They are listed
   in [The steps](#the-steps).

## The steps

| # | Step | Walkthrough | Done when |
| --- | --- | --- | --- |
| 1 | `bootstrap_runtime` | Decision 7 | Live: `/runtime-context/` reports `ready` |
| 2 | `create_example_tables` | Decision 8 | Marked when the set is created |
| 3 | `read_a_table` | `example_price`: Details (columns, types, the foreign key), Description (what `close_price` means), Rows, then the ULM diagram | End of walkthrough |
| 4 | `query_your_tables` | Data Sources, the runtime source, **Query builder**: a select on `example_price`, then a join that adds each instrument's `symbol` | End of walkthrough |
| 5 | `group_in_a_namespace` | Namespaces, **Create namespace**, then **Add to a namespace** on an example table | Live: a namespace the person owns holds a table |
| 6 | `share_with_your_team` | The namespace's **Access** tab: grant a Team `data_viewer`, then **Explain** for a colleague | Live: the namespace has a role the person granted, besides their own |
| 7 | `check_who_can_see` | The namespace's **Access map** and access history | End of walkthrough |
| 8 | `remove_example_tables` | Delete `example_instrument`: the impact pre-flight shows that `example_price` depends on it. Then delete both | Marked once `/tutorial-examples/` answers no tables |

- Steps 2 to 8 are `user` steps.
- Step 5 proposes a namespace name from the person's name, as names are unique in the
  catalog. A name already taken shows its error as it is.
- Step 6 asks whether the person works in a Team. Without one, its walkthrough says that
  Teams come from the platform, and it is marked done at its end.
- Two steps are offered only where they apply:
  - `trace_where_data_comes_from`, over Runs: an invocation's timeline, lineage graph and
    logs. Only when the person can see an updater, as the example tables have none.
  - `ask_the_analyst`: only where `/runtime-context/` names a hosted Analyst.

## The API's design

### The table `tutorial_step_record`

| Column | Meaning |
| --- | --- |
| `uid` | Primary key |
| `scope` | `organization` or `user`: the step's scope as the request declared it |
| `user_uid` | The person; empty on the Organization's record of an organization step |
| `step_key` | `^[a-z][a-z0-9_]{0,63}$` |
| `completed_at`, `completed_how`, `completed_by_uid` | The completion: `marked` from `mark_done`, never `recorded` (the API records nothing on its own) |
| `first_completed_at` | Kept when the step is redone |
| `answer`, `answered_at` | The answer to the step's question and when it was given |
| `turned_off_at` | Only on a person's own record |
| `created_at`, `updated_at` | |

- **Rows:**
  - An organization step's completion and answer are on its Organization record (no
    `user_uid`).
  - A user step's completion and answer, and each person's turned-off state on any step, are
    on that person's record.
- **Uniqueness:** one Organization record per `step_key`, and one record per person per
  `step_key`.
- **Read:**
  - The Organization's records, and the caller's own.
  - An organization step takes its completion and answer from the Organization record and
    `turned_off` from the caller's record.
  - A step without a record is not listed.
- **Actions** follow the contract:
  - `mark_done` completes the step if it is not complete.
  - `redo` clears the completion and the answer, and keeps `first_completed_at`.
  - `answer` records the answer and its time.
  - `turn_off` and `turn_on` set the caller's own `turned_off_at`.
- **Validation:** the request is checked against `command-center.tutorial_step_action@v1`; a
  key or body outside it gets `400`.
- **Cap:** the number of records a person, and the Organization, can hold is capped. The
  owner sets the value when this is built.

### The example tables

```http
GET  /tutorial-examples/
POST /tutorial-examples/
```

- **The set:** the tables labelled `tutorial_example` that the caller created
  (`created_by_user_uid`). Both routes answer it, with `tables` empty when there is none:

  ```json
  {"tables": [{"example": "instrument", "uid": "<uid>"},
              {"example": "price", "uid": "<uid>"}]}
  ```

- **Create:** `POST` creates what the set lacks, then answers the set.
  - A person has at most one set. A repeat creates nothing.
  - A request that failed part-way is finished by the next one.
  - A workload gets `403 tutorial_person_only`, as on the progress routes.
- **The tables** are relational, on the runtime DataSource, in its default schema:

  | Table | Columns | Rows |
  | --- | --- | --- |
  | `example_instrument_<suffix>` | `uid` (primary key), `symbol`, `name` | 3 |
  | `example_price_<suffix>` | `uid` (primary key), `instrument_uid` (foreign key to the instrument table), `price_date`, `close_price` | 15: five days for each instrument |

  - `<suffix>` is random and the same for both tables of a set, so two sets never share a
    physical name.
  - Every column has a description. `close_price` says what the price is: the closing price
    of the day, in US dollars.
  - The rows are fixed values in the API's code. The API writes them with the ordinary row
    writes, as the caller.
  - The caller owns both tables, so ADR 0007's database enforcement applies to them as to any
    table the caller creates.
- **Engines:** the documentation says API-created tables need PostgreSQL today. The shared
  relational creation (`backends/relational.py`) may also serve SQLite, MySQL and SQL Server.
  The local runtime is SQLite, so this is checked before anything else is built, and the
  missing engines are added.

### The Admin

- Its pages declare `data-onboarding-anchor` on the elements the walkthroughs point at, as
  kebab-case names.
- One `GuideLayer` is mounted inside the Admin's router, with the Admin's `translate`, its
  `navigate` and the person's public uid from the host context.
- The guide's state uses the SDK's `createTutorialGuideState` with the storage prefix
  `metatables.tutorial`.
- A step card shows the current step of the tutorial the person is in. It opens by itself
  the first time a step is pending, unless the person minimized it.
- The SDK's own words (Next, Hide steps, Take me there, the statuses) come from the SDK's
  localization, translated by the Admin's provider.
- When a walkthrough ends on a step that `marksDoneAtEnd`, the Admin sends `mark_done`.
  Otherwise it reads the progress again.
- Until the bootstrap is `ready`, it reads only `/runtime-context/` and shows only the
  bootstrap step (decision 7).
- It reads and creates the example tables through `/tutorial-examples/`, with the same API
  client, and walks the tables whose uids that route answers.

## Consequences

- MetaTables keeps everything its tutorial needs. The platform and Command Center hold nothing
  of it and show nothing of it.
- Progress is per Environment. Each Environment's API has its own runtime database, so a
  person who finished a step in development sees it to do in production. The live readings
  are per Environment too, because the data is.
- The API gains one system table, the two progress routes and `/tutorial-examples/`. The
  table holds no data of any table and grants nothing, so ADR 0007's database enforcement and
  the roles of ADR 0024 do not change.
- The example tables are ordinary tables. Admins see them, the security check covers them,
  and a person who never reaches the last step keeps them. Like the progress, they are per
  Environment.
- The Admin needs SDK 0.5.22 or later.
- The contracts are the SDK's released schemas. A change to them is a new contract version
  in the SDK, adopted here.

## Not decided here

- The words of every step, beyond what decision 7 asks the introduction to say.
- A tutorial for admins, such as registering a DataSource and running the security check.
- The value of the record cap.
- Removing example tables that a person leaves behind.
- Whether the Python client or the Analyst ever read the progress. Today only the Admin does.

## Verification when built

- First, API-created tables on SQLite, with a foreign key. Until they work, the local runtime
  cannot offer the example tables.
- API tests:
  - The two routes, run against the SDK 0.5.22 schemas and fixtures.
  - A person's `user` steps.
  - An admin's `organization` steps, and `403 tutorial_admin_required` for anyone else.
  - `403 tutorial_person_only` for a workload.
  - `redo` clearing the answer.
  - Turned-off state staying each person's own.
  - `POST /tutorial-examples/` creating both tables, the foreign key, the label, the
    descriptions and the rows, owned by the caller.
  - A repeat creating nothing, and a failure after the first table finished by the next
    request.
  - `GET /tutorial-examples/` answering only the caller's set.
- The migration: upgrade and downgrade on SQLite. Other engines run only if container tests
  are asked for.
- Admin tests:
  - Every path anchor is declared in the Admin's source (`findDeclaredGuideAnchors`).
  - The wording rules hold in every language (`tutorialWordingProblems`).
- In a browser, locally and inside Command Center:
  - the bootstrap step on a new local SQLite file, and hosted on an Environment whose Secret
    is missing, with no progress read until the status is `ready`;
  - the introduction on a person's first card, also when the bootstrap was already `ready`,
    and the video opening from inside Command Center;
  - the example tables created, walked and removed, with step 2 still done afterwards;
  - a walkthrough from its start, and from a step chosen in the list;
  - a pause and Continue;
  - a question answered;
  - a step marked done at the end of its walkthrough, and read done after a reload.
