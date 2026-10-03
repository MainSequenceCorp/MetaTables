"""Main Sequence Job: prepare the declared runtime database before the API rolls out.

The deployment workflow runs this from the candidate image. It is exactly
`metatables runtime upgrade`: read runtime_database from the API's
configuration.yaml and its Environment Secret, check the login can secure the
database, apply system migrations and register the runtime DataSource. A
failure blocks the rollout.
"""

from metatables.cli.app import app

app(["runtime", "upgrade"], prog_name="metatables")
