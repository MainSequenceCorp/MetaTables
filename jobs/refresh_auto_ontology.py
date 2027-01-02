"""Main Sequence Job: bring Auto Ontology up to date with MetaTables (ADR 0038).

It runs after each deployment of Auto Ontology and once a day. First Auto Ontology reads the
names, columns and keys of the tables shared with this branch, never their rows. Then
MetaTables sends what authors wrote: descriptions and concepts. A second run changes nothing.
"""

import json
import sys

from api.auto_ontology.database import read
from metatables.api.app.bootstrap import declared_runtime, own_read_login
from metatables.api.ontology import send_everything, what_to_read

with declared_runtime() as runtime:
    if runtime is None:
        result = {"status": "skipped", "reason": "migration_required"}
    else:
        found = read(own_read_login(runtime), *what_to_read(runtime.factory))
        result = {"status": "ok", **found, **send_everything(runtime.factory)}
print(json.dumps(result))
sys.exit(1 if result.get("refused") else 0)
