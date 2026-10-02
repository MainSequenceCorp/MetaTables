"""Main Sequence Job: upgrade the active MetaTables runtime before the API rolls out.

The deployment workflow runs this from the candidate API image. It is exactly
`metatables runtime upgrade`; a failure blocks the rollout.
"""

from metatables.cli.app import app

app(["runtime", "upgrade"], prog_name="metatables")
