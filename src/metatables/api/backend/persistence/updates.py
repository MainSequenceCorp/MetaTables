"""Internal updater catalog commands; execution and authorization are separate."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from metatables.api.backend.domain.catalog_rules import CatalogInvariantError
from metatables.api.backend.persistence.locking import lock_catalog, lock_row
from metatables.api.backend.persistence.models import (
    MetaTable,
    TimeIndexTable,
    UpdateDependency,
    UpdateDetails,
    UpdateInvocation,
    UpdateNode,
    UpdateRun,
    UpdateTableDependency,
    utc_now,
)


class UpdateExecutionActive(CatalogInvariantError):
    """Another run holds this update's execution; ``run_uid`` names it (MetaTables #148)."""

    code = "update_execution_active"

    def __init__(self, run_uid: UUID | None):
        super().__init__("Update execution is already active")
        self.run_uid = run_uid


class UpdateRepository:
    def __init__(self, session: Session):
        self.session = session

    def get_or_create_update(
        self,
        *,
        output_table_uid: UUID,
        update_hash: str,
        build_configuration: dict,
        code_repository_branch_uid: UUID | None,
        source_code_git_hash: str | None = None,
        source_code_ref: str | None = None,
    ) -> tuple[UpdateNode, bool]:
        """Find by updater identity; only a creation takes the catalog lock.

        Every run asks for its updates here, and most find them, so finding one
        never waits for the catalog (MetaTables #162).
        """
        table = self.session.get(MetaTable, output_table_uid)
        if table is None or self.session.get(TimeIndexTable, output_table_uid) is None:
            raise CatalogInvariantError("Output must be a registered time-index table")
        identity = select(UpdateNode).where(
            UpdateNode.output_table_uid == output_table_uid,
            UpdateNode.update_hash == update_hash,
        )
        existing = self.session.scalar(identity)
        if existing is not None:
            return existing, False
        lock_catalog(self.session)
        existing = self.session.scalar(identity.with_for_update())
        if existing is not None:
            return existing, False
        return self.register_update(
            output_table_uid=output_table_uid,
            update_hash=update_hash,
            build_configuration=build_configuration,
            code_repository_branch_uid=code_repository_branch_uid,
            source_code_git_hash=source_code_git_hash,
            source_code_ref=source_code_ref,
        ), True

    def register_update(
        self,
        *,
        output_table_uid: UUID,
        update_hash: str,
        build_configuration: dict,
        code_repository_branch_uid: UUID | None = None,
        source_code_git_hash: str | None = None,
        source_code_ref: str | None = None,
    ) -> UpdateNode:
        output = self.session.get(TimeIndexTable, output_table_uid)
        table = self.session.get(MetaTable, output_table_uid)
        if output is None or table is None:
            raise CatalogInvariantError("Output must be a registered time-index table")
        if not update_hash or len(update_hash) > 63:
            raise CatalogInvariantError("update_hash must be 1–63 characters")
        if not isinstance(build_configuration, dict):
            raise CatalogInvariantError("build_configuration must be an object")
        update = UpdateNode(
            output_table_uid=table.uid,
            code_repository_branch_uid=code_repository_branch_uid,
            update_hash=update_hash,
            build_configuration=build_configuration,
            table_updater_source_code_git_hash=source_code_git_hash,
            table_updater_source_code_ref=source_code_ref,
        )
        self.session.add(update)
        self.session.flush()
        self.session.add(UpdateDetails(update_uid=update.uid))
        self.session.flush()
        return update

    def add_upstream_update(self, *, update_uid: UUID, upstream_uid: UUID) -> None:
        update = self.session.get(UpdateNode, update_uid)
        upstream = self.session.get(UpdateNode, upstream_uid)
        if update is None or upstream is None:
            raise CatalogInvariantError("Both update nodes must exist")
        lock_catalog(self.session)
        if update_uid == upstream_uid or self._reachable(upstream_uid, update_uid):
            raise CatalogInvariantError("Update dependencies must form a directed acyclic graph")
        if self.session.get(UpdateDependency, (update_uid, upstream_uid)) is None:
            self.session.add(
                UpdateDependency(update_uid=update_uid, upstream_update_uid=upstream_uid)
            )
            self.session.flush()

    def add_upstream_table(self, *, update_uid: UUID, table_uid: UUID) -> None:
        update = self.session.get(UpdateNode, update_uid)
        table = self.session.get(MetaTable, table_uid)
        time_index = self.session.get(TimeIndexTable, table_uid)
        if update is None or table is None or time_index is None:
            raise CatalogInvariantError("Update and upstream time-index table must exist")
        lock_catalog(self.session)
        if self.session.get(UpdateTableDependency, (update_uid, table_uid)) is None:
            self.session.add(
                UpdateTableDependency(update_uid=update_uid, upstream_table_uid=table_uid)
            )
            self.session.flush()

    def clear_dependencies(self, *, update_uid: UUID) -> dict[str, object]:
        """Remove both edge kinds and reset the node's cached dependency state."""
        update = self.session.get(UpdateNode, update_uid)
        if update is None:
            raise CatalogInvariantError("Update node does not exist")
        lock_catalog(self.session)
        update_count = self.session.scalar(
            select(func.count()).select_from(UpdateDependency).where(
                UpdateDependency.update_uid == update_uid
            )
        ) or 0
        table_count = self.session.scalar(
            select(func.count()).select_from(UpdateTableDependency).where(
                UpdateTableDependency.update_uid == update_uid
            )
        ) or 0
        self.session.execute(
            delete(UpdateDependency).where(UpdateDependency.update_uid == update_uid)
        )
        self.session.execute(
            delete(UpdateTableDependency).where(UpdateTableDependency.update_uid == update_uid)
        )
        update.ogm_dependencies_linked = False
        update.all_dependencies_update_priority = None
        self.session.flush()
        return {
            "uid": str(update.uid),
            "cleared_update_dependency_count": update_count,
            "cleared_table_dependency_count": table_count,
            "ogm_dependencies_linked": False,
            "all_dependencies_update_priority": None,
        }

    def start_execution(
        self,
        *,
        update_uid: UUID,
        execution_uid: str | None = None,
        trace_id: str | None = None,
        actor_user_uid: UUID | None = None,
    ) -> UpdateRun:
        """Start a run of the update; the caller holds its details row (``lock_row``, MetaTables #167).

        That row lock, not the catalog lock, keeps two runs of one update from overlapping.
        ``trace_id`` is the platform trace of the starting request (ADR 0034).
        """
        update = self.session.get(UpdateNode, update_uid)
        if update is None:
            raise CatalogInvariantError("Update node does not exist")
        if execution_uid in (None, ""):
            execution_uid = str(uuid4())
        elif not isinstance(execution_uid, str) or len(execution_uid) > 255:
            raise CatalogInvariantError("execution_uid must be a string with at most 255 characters")
        details = self.session.get(UpdateDetails, update_uid)
        if details is None:
            raise CatalogInvariantError("Update details do not exist")
        if details.active_update:
            raise UpdateExecutionActive(details.execution_run_uid)
        run = UpdateRun(
            update_uid=update_uid,
            started_at=utc_now(),
            execution_uid=execution_uid,
            trace_id=trace_id,
            updated_by_user_uid=actor_user_uid,
        )
        self.session.add(run)
        self.session.flush()
        details.active_update = True
        details.execution_run_uid = run.uid
        details.error_on_last_update = False
        details.active_update_status = "U"
        self.session.flush()
        return run

    def create_run_record(
        self,
        *,
        update_uid: UUID,
        started_at: datetime,
        ended_at: datetime | None = None,
        error_on_update: bool = False,
        execution_uid: str | None = None,
        actor_user_uid: UUID | None = None,
    ) -> UpdateRun:
        """Create a historical run without changing current execution state.

        It ran in no trace this API saw, so it records none (ADR 0034).
        """
        update = self.session.get(UpdateNode, update_uid)
        if update is None:
            raise CatalogInvariantError("Update node does not exist")
        if execution_uid is not None and len(execution_uid) > 255:
            raise CatalogInvariantError("execution_uid must have at most 255 characters")
        lock_catalog(self.session)
        run = UpdateRun(
            update_uid=update_uid,
            started_at=started_at,
            ended_at=ended_at,
            error_on_update=error_on_update,
            execution_uid=execution_uid,
            updated_by_user_uid=actor_user_uid,
        )
        self.session.add(run)
        self.session.flush()
        return run

    def finish_execution(
        self, *, update_uid: UUID, run_uid: UUID, error_on_update: bool, close_invocation: bool = False,
        reason: str | None = None,
    ) -> UpdateRun:
        """End the run, locking its row, its invocation's and the update's details, in that order.

        A start locks the invocation and then the details, so the two never wait on each
        other in a circle; nodes of one invocation that end at the same time update its
        node states one after another (ADR 0032, MetaTables #167).
        """
        if reason is not None and not error_on_update:
            raise CatalogInvariantError("A run ended for a reason is a failed run")
        update = self.session.get(UpdateNode, update_uid)
        if update is None:
            raise CatalogInvariantError("Update node does not exist")
        run = lock_row(self.session, UpdateRun, run_uid)
        if run is None or run.update_uid != update_uid:
            raise CatalogInvariantError("Run does not belong to this update")
        if run.invocation_uid is not None:
            lock_row(self.session, UpdateInvocation, run.invocation_uid)
        details = lock_row(self.session, UpdateDetails, update_uid)
        if run.ended_at is not None:
            # Imported history has no admission identity and must not be treated
            # as a replay of an execution completion.
            if run.admission_uid is None and (details is None or details.execution_run_uid != run_uid):
                raise CatalogInvariantError("Run is not the execution of this update")
            if run.error_on_update != error_on_update:
                raise CatalogInvariantError("Completed run result cannot change")
            return run
        if details is None or details.execution_run_uid != run_uid:
            raise CatalogInvariantError("Run is not the execution of this update")
        if not details.active_update:
            raise CatalogInvariantError("Run is not the active execution of this update")
        from metatables.api.backend.persistence.run_graphs import finish_node
        finish_node(self.session, run, error_on_update, close_invocation, reason)
        ended_at = utc_now()
        run.ended_at = ended_at
        run.error_on_update = error_on_update
        details.active_update = False
        details.update_pid = 0
        details.error_on_last_update = error_on_update
        details.last_update = ended_at
        details.active_update_status = "E" if error_on_update else "S"
        self.session.flush()
        return run

    def patch_details(self, *, update_uid: UUID, values: dict) -> UpdateDetails:
        writable = {
            "active_update",
            "update_pid",
            "error_on_last_update",
            "last_update",
            "update_statistics",
            "active_update_status",
            "update_priority",
        }
        if not isinstance(values, dict):
            raise CatalogInvariantError("Update details patch must be an object")
        unknown = set(values) - writable
        if unknown:
            raise CatalogInvariantError(f"Unknown update details fields: {sorted(unknown)}")
        update = self.session.get(UpdateNode, update_uid)
        if update is None:
            raise CatalogInvariantError("Update node does not exist")
        lock_catalog(self.session)
        details = self.session.get(UpdateDetails, update_uid, with_for_update=True)
        if details is None:
            raise CatalogInvariantError("Update details do not exist")
        for name, value in values.items():
            setattr(details, name, value)
        if "last_update" not in values:
            details.last_update = utc_now()
        self.session.flush()
        return details

    def list_runs(self, *, update_uid: UUID, limit: int = 100) -> list[UpdateRun]:
        if self.session.get(UpdateNode, update_uid) is None:
            raise CatalogInvariantError("Update node does not exist")
        bounded_limit = max(1, min(int(limit), 500))
        return list(
            self.session.scalars(
                select(UpdateRun)
                .where(UpdateRun.update_uid == update_uid)
                .order_by(UpdateRun.started_at.desc(), UpdateRun.uid.desc())
                .limit(bounded_limit)
            )
        )

    def _reachable(self, start_uid: UUID, target_uid: UUID) -> bool:
        visited: set[UUID] = set()
        frontier = [start_uid]
        while frontier:
            current = frontier.pop()
            if current == target_uid:
                return True
            if current in visited:
                continue
            visited.add(current)
            frontier.extend(
                self.session.scalars(
                    select(UpdateDependency.upstream_update_uid).where(
                        UpdateDependency.update_uid == current
                    )
                )
            )
        return False
