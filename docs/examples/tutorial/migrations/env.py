from __future__ import annotations

from metatables.examples.tutorial.migrations import migration
from metatables.migrations.env import run_mainsequence_alembic_env

run_mainsequence_alembic_env(default_provider=migration)
