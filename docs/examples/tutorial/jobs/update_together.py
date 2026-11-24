"""The orchestrator Job's script: the tutorial's two heads, every node in its own Job run.

``NODE_JOB`` is the ``spec.name`` of the node Job in the workflow file. Without
``node_job`` the same call runs the whole graph in this process.
"""

import json

from metatables.examples.tutorial.updaters import run_together

NODE_JOB = "Updater node"

if __name__ == "__main__":
    print(json.dumps(run_together(node_job=NODE_JOB), indent=2), flush=True)
