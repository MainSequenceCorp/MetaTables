"""Main Sequence Job: prepare Auto Ontology's tables before its API rolls out (ADR 0038).

The deployment workflow runs this from the candidate image, after MetaTables' own migrations. It
applies Auto Ontology's migrations in the schema auto_ontology of MetaTables' database. A failure
blocks Auto Ontology's rollout, not the MetaTables API's.
"""

from api.auto_ontology.database import upgrade

upgrade()
