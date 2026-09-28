"""Application-owned actor admission and Team membership."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from api.backend.domain.catalog_rules import CatalogInvariantError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.persistence.models import (
    ApplicationTeam,
    ApplicationTeamMember,
    EnvironmentPolicy,
    OrganizationMember,
)


class MissingEnvironmentPolicy(RuntimeError):
    """The application has not bound this runtime Environment to an Organization."""


class ActorMembershipRepository:
    """Catalog transactions own mutations; request admission always reads the DB."""

    def __init__(self, session: Session):
        self.session = session

    def set_organization_member(
        self,
        *,
        organization_uid: UUID,
        user_uid: UUID,
        active: bool,
    ) -> OrganizationMember:
        member = self.session.get(OrganizationMember, (organization_uid, user_uid))
        if member is None:
            member = OrganizationMember(
                organization_uid=organization_uid,
                user_uid=user_uid,
                is_active=active,
            )
            self.session.add(member)
        else:
            member.is_active = active
        self.session.flush()
        return member

    def set_team(
        self, *, organization_uid: UUID, team_uid: UUID, active: bool
    ) -> ApplicationTeam:
        team = self.session.get(ApplicationTeam, team_uid)
        if team is None:
            team = ApplicationTeam(
                uid=team_uid, organization_uid=organization_uid, is_active=active
            )
            self.session.add(team)
        else:
            if team.organization_uid != organization_uid:
                raise CatalogInvariantError("Team belongs to another Organization")
            team.is_active = active
        self.session.flush()
        return team

    def set_team_membership(
        self,
        *,
        organization_uid: UUID,
        team_uid: UUID,
        user_uid: UUID,
        member: bool,
    ) -> bool:
        team = self.session.get(ApplicationTeam, team_uid)
        if team is None or team.organization_uid != organization_uid:
            raise CatalogInvariantError("Team does not exist in this Organization")
        organization_member = self.session.get(
            OrganizationMember, (organization_uid, user_uid)
        )
        if organization_member is None:
            raise CatalogInvariantError("User is not a MetaTables Organization member")
        existing = self.session.get(ApplicationTeamMember, (team_uid, user_uid))
        if member and existing is None:
            self.session.add(ApplicationTeamMember(team_uid=team_uid, user_uid=user_uid))
            self.session.flush()
            return True
        if not member and existing is not None:
            self.session.delete(existing)
            self.session.flush()
            return True
        return False

    def resolve_actor(
        self,
        *,
        environment_uid: UUID,
        user_uid: UUID,
        authenticated_organization_uid: UUID | None = None,
    ) -> TrustedActorFacts | None:
        """Use SDK Organization scope locally; require catalog admission otherwise."""
        policy = self.session.get(EnvironmentPolicy, environment_uid)
        if authenticated_organization_uid is None:
            if policy is None:
                raise MissingEnvironmentPolicy("Environment is not configured in MetaTables")
            organization_uid = policy.organization_uid
        else:
            organization_uid = authenticated_organization_uid
            if policy is not None and policy.organization_uid != organization_uid:
                raise CatalogInvariantError("SDK Organization does not match catalog")
        member = self.session.get(
            OrganizationMember, (organization_uid, user_uid)
        )
        if member is None and authenticated_organization_uid is None:
            return None
        if member is not None and not member.is_active:
            return None
        team_uids = frozenset(
            self.session.scalars(
                select(ApplicationTeam.uid)
                .join(
                    ApplicationTeamMember,
                    ApplicationTeamMember.team_uid == ApplicationTeam.uid,
                )
                .where(
                    ApplicationTeam.organization_uid == organization_uid,
                    ApplicationTeam.is_active.is_(True),
                    ApplicationTeamMember.user_uid == user_uid,
                )
            )
        )
        return TrustedActorFacts(
            user_uid=user_uid,
            organization_uid=organization_uid,
            environment_uid=environment_uid,
            user_active=True,
            active_team_uids=team_uids,
        )
