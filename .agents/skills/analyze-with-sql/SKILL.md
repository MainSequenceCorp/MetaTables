---
name: analyze-with-sql
description: Answer a data question by running read-only SQL on MetaTables and reporting the result with the SQL that produced it. Use when someone asks for numbers, trends, comparisons or rows from MetaTables data.
---

# Analyze with SQL

Input: a data question. Output: the answer, the SQL that ran and the tables it read.

1. Find the tables with the `discover-tables` workflow first; never guess names.
2. Write one query in the dialect of the table's `engine`, using its physical name.
   Establish the grain and join keys, filter time-index tables on their time index
   within the covered range, and aggregate or `LIMIT` the query.
3. Run it with `run_sql`, passing the uid of a table it reads. All tables in a query
   must share that table's DataSource. If the DataSource does not accept SQL, use
   `preview_rows`.
4. Fix failing SQL from the error message; never invent numbers.
5. Leave columns `describe_table` marks `encrypted` out of every query: their values
   are opaque envelopes that cannot be read, filtered or compared. Tell the person the
   application that owns the table holds the key.

Report what the data shows, what you infer and what remains unresolved, and say when
results were truncated. End with the SQL and the tables it read.

Side effects: none. The database enforces the grants of the person you are answering and
refuses writes.
