"""Local label catalog and target links; callers own transaction and admission."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Literal
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from api.backend.domain.label_rules import (
    LabelInvariantError,
    label_slug,
    normalize_label_name,
)
from api.backend.persistence.models import (
    Label,
    MetaTable,
    MetaTableLabel,
    UpdateNode,
    UpdateNodeLabel,
)

LabelTargetKind = Literal["meta_table", "update_node"]


class LabelRepository:
    """Label operations scoped by local target UID and Organization UID."""

    def __init__(self, session: Session):
        self.session = session

    def get_or_create(
        self,
        *,
        organization_uid: UUID,
        name: str,
        created_by_user_uid: UUID | None = None,
    ) -> tuple[Label, bool]:
        normalized_name = normalize_label_name(name)
        slug = label_slug(normalized_name)
        existing = self.session.scalar(
            select(Label).where(
                Label.organization_uid == organization_uid,
                Label.slug == slug,
            )
        )
        if existing is not None:
            if not existing.is_active:
                raise LabelInvariantError("Inactive label cannot be assigned")
            return existing, False
        label = Label(
            organization_uid=organization_uid,
            name=normalized_name,
            slug=slug,
            created_by_user_uid=created_by_user_uid,
        )
        self.session.add(label)
        self.session.flush()
        return label, True

    def _target(self, *, kind: LabelTargetKind, uid: UUID, organization_uid: UUID):
        if kind == "meta_table":
            model, link_model, target_field = MetaTable, MetaTableLabel, "meta_table_uid"
        elif kind == "update_node":
            model, link_model, target_field = UpdateNode, UpdateNodeLabel, "update_uid"
        else:
            raise LabelInvariantError("Unsupported label target kind")
        target = self.session.get(model, uid)
        if target is None or target.organization_uid != organization_uid:
            raise LabelInvariantError("Label target does not exist in this Organization")
        return link_model, target_field

    def _resolve(
        self,
        *,
        organization_uid: UUID,
        names: Iterable[str],
        label_uids: Iterable[UUID],
        create_missing: bool,
        created_by_user_uid: UUID | None,
    ) -> dict[UUID, Label]:
        resolved = {}
        for label_uid in label_uids:
            if not isinstance(label_uid, UUID):
                raise LabelInvariantError("Label UID must be a UUID")
            label = self.session.get(Label, label_uid)
            if label is None or label.organization_uid != organization_uid or not label.is_active:
                raise LabelInvariantError("Label UID is unknown in this Organization")
            resolved[label.uid] = label
        for raw_name in names:
            if isinstance(raw_name, str) and not raw_name.strip():
                continue
            name = normalize_label_name(raw_name)
            slug = label_slug(name)
            label = self.session.scalar(
                select(Label).where(
                    Label.organization_uid == organization_uid,
                    Label.slug == slug,
                    Label.is_active.is_(True),
                )
            )
            if label is None and create_missing:
                label, _ = self.get_or_create(
                    organization_uid=organization_uid,
                    name=name,
                    created_by_user_uid=created_by_user_uid,
                )
            if label is not None:
                resolved[label.uid] = label
        return resolved

    def list_for_target(
        self, *, kind: LabelTargetKind, target_uid: UUID, organization_uid: UUID
    ) -> tuple[Label, ...]:
        link_model, target_field = self._target(
            kind=kind, uid=target_uid, organization_uid=organization_uid
        )
        return tuple(
            self.session.scalars(
                select(Label)
                .join(link_model, link_model.label_uid == Label.uid)
                .where(getattr(link_model, target_field) == target_uid)
                .order_by(Label.name, Label.uid)
            )
        )

    def mutate_target(
        self,
        *,
        kind: LabelTargetKind,
        target_uid: UUID,
        organization_uid: UUID,
        mode: Literal["add", "remove", "replace"],
        names: Iterable[str] = (),
        label_uids: Iterable[UUID] = (),
        created_by_user_uid: UUID | None = None,
    ) -> tuple[Label, ...]:
        """Add/remove/replace label links; permission admission is external."""
        if mode not in ("add", "remove", "replace"):
            raise LabelInvariantError("Unknown label mutation mode")
        link_model, target_field = self._target(
            kind=kind, uid=target_uid, organization_uid=organization_uid
        )
        resolved = self._resolve(
            organization_uid=organization_uid,
            names=names,
            label_uids=label_uids,
            create_missing=mode != "remove",
            created_by_user_uid=created_by_user_uid,
        )
        desired = set(resolved)
        existing = set(
            self.session.scalars(
                select(link_model.label_uid).where(getattr(link_model, target_field) == target_uid)
            )
        )
        if mode == "replace":
            to_remove, to_add = existing - desired, desired - existing
        elif mode == "add":
            to_remove, to_add = set(), desired - existing
        else:
            to_remove, to_add = desired & existing, set()
        if to_remove:
            self.session.execute(
                delete(link_model).where(
                    getattr(link_model, target_field) == target_uid,
                    link_model.label_uid.in_(to_remove),
                )
            )
        for label_uid in to_add:
            self.session.add(
                link_model(
                    **{
                        target_field: target_uid,
                        "label_uid": label_uid,
                        "created_by_user_uid": created_by_user_uid,
                    }
                )
            )
        self.session.flush()
        return self.list_for_target(
            kind=kind, target_uid=target_uid, organization_uid=organization_uid
        )
