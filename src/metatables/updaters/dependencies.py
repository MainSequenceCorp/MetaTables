from __future__ import annotations

from metatables.updaters.time_index_table_refs import TimeIndexTableRef

from .updaters import TimeIndexTableUpdater

type TableDependency = TimeIndexTableUpdater | TimeIndexTableRef

__all__ = ["TableDependency"]
