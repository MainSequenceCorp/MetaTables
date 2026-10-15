"""Main Sequence Job: the daily MetaTables security check (ADR 0023).

The workflow schedules it daily at 03:00 UTC, and the Admin's "Run security
check now" starts it with `--trigger admin`. It is exactly
`metatables runtime check-security`: read runtime_database from the API's
configuration.yaml and its Environment Secret, compare everything MetaTables
secures with the catalog's plan, repair what differs and record the outcome.
A failed check fails the run; caller SQL is never paused.
"""

import sys

from metatables.cli.app import app

app(["runtime", "check-security", *sys.argv[1:]], prog_name="metatables")
