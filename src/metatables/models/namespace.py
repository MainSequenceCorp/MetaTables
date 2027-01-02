"""Namespaces and the access roles namespaces and tables share (ADR 0024)."""

from __future__ import annotations

import datetime
from collections.abc import Mapping
from typing import Any, ClassVar, Literal
from uuid import UUID

from mainsequence.client.base import BasePydanticModel
from mainsequence.client.exceptions import raise_for_response

from metatables.client.endpoint import pin_api_endpoint
from metatables.models import base
from metatables.models.base import _MetaTablesBaseObjectOrm

Role = Literal["metadata_viewer", "data_viewer", "data_writer", "editor", "owner"]


class _AccessRoles:
    """Roles on a namespace or table (ADR 0024): read, grant, revoke and explain."""

    @pin_api_endpoint
    def get_access(self, *, timeout=None) -> dict[str, Any]:
        """Bindings on this object, inherited ones, your own role and the access revision.

        Needs ``get_access`` on the object (``editor`` or ``owner``)."""
        return self._access_request("GET", "access/", timeout=timeout)

    @pin_api_endpoint
    def grant_role(self, principal_uid: str, role: Role, *,
                   principal_kind: Literal["user", "team", "branch"] = "user",
                   timeout=None) -> dict[str, Any]:
        """Grant ``role`` to a User, Team or code repository branch, replacing its current
        binding on this object. A branch (ADR 0029) is named by its branch UID: every workload
        declared on it gets the role, and it is never granted ``owner``."""
        uid = str(UUID(str(principal_uid)))
        current = self._access_request("GET", "access/me/", timeout=timeout)
        return self._access_request("POST", "access/changes/", body={
            "revision": current["revision"],
            "grant": [{"principal_kind": principal_kind, "principal_uid": uid, "role": role}]}, timeout=timeout)

    @pin_api_endpoint
    def revoke_role(self, principal_uid: str, *, principal_kind: Literal["user", "team", "branch"] = "user",
                    timeout=None) -> dict[str, Any]:
        """Remove a User's, Team's or branch's binding; access through other bindings remains."""
        uid = str(UUID(str(principal_uid)))
        current = self._access_request("GET", "access/me/", timeout=timeout)
        return self._access_request("POST", "access/changes/", body={
            "revision": current["revision"],
            "revoke": [{"principal_kind": principal_kind, "principal_uid": uid}]}, timeout=timeout)

    @pin_api_endpoint
    def allowed_actions(self, *, timeout=None) -> list[str]:
        """The actions you hold on this object."""
        return self._access_request("GET", "access/me/", timeout=timeout)["allowed_actions"]

    @pin_api_endpoint
    def explain(self, action: str, *, user_uid: str | None = None, timeout=None) -> dict[str, Any]:
        """Why you, or another User, can or cannot do ``action`` on this object."""
        params = {"action": action, **({"user_uid": str(UUID(str(user_uid)))} if user_uid else {})}
        return self._access_request("GET", "access/explain/", params=params, timeout=timeout)

    def _access_request(self, method, action, *, body=None, params=None, timeout=None):
        payload = {"json": body} if body is not None else {"params": params or {}}
        response = base.make_request(s=type(self).build_session(), loaders=type(self).LOADERS, r_type=method,
            url=f"{self._access_base_url()}/{self._public_uid()}/{action}", payload=payload, time_out=timeout)
        raise_for_response(response, payload=payload)
        return response.json()


class Namespace(_AccessRoles, BasePydanticModel, _MetaTablesBaseObjectOrm):
    """A database schema, whose roles apply to every table in it (ADR 0024 and ADR 0042).

    On MySQL it is a database. SQLite has no schemas: there the namespace only begins the
    names of its tables, as in ``ledger__account``.
    """
    uid: str
    data_source_uid: str | None = None
    name: str
    description: str | None = None
    created_at: datetime.datetime | None = None
    relational_table_count: int = 0
    time_index_table_count: int = 0

    ROOT_URL: ClassVar[str | None] = None
    ENDPOINT: ClassVar[str] = "namespaces"
    FILTERSET_FIELDS: ClassVar[dict[str, list[str]]] = {"search": ["exact"]}

    @classmethod
    @pin_api_endpoint
    def create(cls, name: str, *, description: str | None = None, timeout=None) -> "Namespace":
        """Create a namespace whose name is free, with its schema; you become its owner.

        The name is cleaned: ``erp-base`` is ``erp_base``. Use the returned ``name``.
        """
        payload = {"json": {"name": name, **({"description": description} if description else {})}}
        response = base.make_request(s=cls.build_session(), loaders=cls.LOADERS, r_type="POST",
                                url=f"{cls.get_object_url().rstrip('/')}/", payload=payload, time_out=timeout)
        raise_for_response(response, payload=payload)
        return cls(**response.json())

    @classmethod
    @pin_api_endpoint
    def declare_branch_access(cls, roles: Mapping[str, str], *, timeout=None) -> dict[str, Any]:
        """Declare the roles of every workload on the caller's own branch (ADR 0029).

        ``roles`` maps namespace names to roles below ``owner``. It replaces the branch's
        previous declaration, so a lost answer is sent again (MetaTables #189). A caller that
        is not a workload with a branch changes nothing and gets ``applied: False``.
        Migration providers call this through ``branch_access``.
        """
        payload = {"json": {"roles": dict(roles)}}
        response = base.resend_unanswered(
            base.make_request, s=cls.build_session(), loaders=cls.LOADERS, r_type="POST",
            url=f"{cls.get_object_url().rstrip('/')}/branch-access/", payload=payload, time_out=timeout)
        raise_for_response(response, payload=payload)
        return response.json()

    @pin_api_endpoint
    def set_owning_branch(self, branch_uid: str, *, timeout=None) -> dict[str, Any]:
        """Move this namespace to the code repository branch that owns it from now on (ADR 0029).

        For an application that moved to another repository or branch: every workload of
        ``branch_uid`` holds ``editor`` here, and the branch that owned the namespace loses
        its role on it. Needs ``namespaces.set_access``; workloads never move a namespace.
        """
        uid = str(UUID(str(branch_uid)))
        current = self._access_request("GET", "access/me/", timeout=timeout)
        return self._access_request("POST", "access/owning-branch/", body={
            "revision": current["revision"], "branch_uid": uid}, timeout=timeout)

    def _public_uid(self) -> str:
        return str(UUID(str(self.uid)))

    @classmethod
    def _access_base_url(cls) -> str:
        return cls.get_object_url().rstrip("/")
