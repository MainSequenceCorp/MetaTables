---
name: discover-tables
description: Find, list and explain the MetaTables that hold some data, with their columns, time coverage and join keys. Use when someone asks where data lives or what a table or column means.
---

# Discover tables

Input: a question or topic, optionally a namespace. Output: the tables that fit, why
they fit, and how they join.

1. Call `deep_search` with 3-6 short noun phrases that describe the data in different
   words: the business concept, synonyms and likely column names. Search again with
   more synonyms when phrases come back keyword-only.
2. Read the described candidates: description, matched columns, time index and covered
   range, and foreign keys. Use `describe_table` for any table you name that was not
   described, including `related` tables that supply join keys.
3. To show what data exists, use `list_namespaces` for the data areas and their table
   counts, then `list_tables` for one namespace. A table can be in several namespaces
   and is listed under each; count it once.
4. To say what writes a time-index table, use `list_table_producers`. Report each
   producer's `update_hash`, source code and `code_repository_branch_uid`, the branch it
   declared when first registered, or that none was recorded.

A column marked `encrypted` holds values encrypted by the application that owns the
table; nobody reads them through MetaTables. Say so when it matters, and never suggest
querying, filtering or comparing it.

Answer with each table's identifier, namespaces, uid and physical name, the columns that
matter, and the join keys between them. When candidates compete, say which you would use
and why. When nothing fits, say so.

Side effects: none; every tool reads with the access of the person you are answering.
