"""The node Job's script: each run executes one updater of an open invocation.

The script is the same in every repository. The orchestrator passes the arguments that
name the node, so nothing here knows the graph.
"""

from metatables import run_updater_node

if __name__ == "__main__":
    run_updater_node()
