"""Application-owned Team membership for already authenticated users."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from api.backend.domain.catalog_rules import CatalogInvariantError
from api.backend.domain.permission_rules import TrustedActorFacts
from api.backend.persistence.models import ApplicationTeam, ApplicationTeamMember


class ActorMembershipRepository:
    """Resolve application groups; platform admission is owned by the backend."""

    def __init__(self, session: Session):
        self.session = session

    def set_team(self, *, team_uid: UUID, active: bool) -> ApplicationTeam:
        team = self.session.get(ApplicationTeam, team_uid)
        if team is None:
            team = ApplicationTeam(uid=team_uid, is_active=active)
            self.session.add(team)
        else:
            team.is_active = active
        self.session.flush()
        return team

    def set_team_membership(self, *, team_uid: UUID, user_uid: UUID, member: bool) -> bool:
        if self.session.get(ApplicationTeam, team_uid) is None:
            raise CatalogInvariantError("Team does not exist")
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

    def resolve_actor(self, *, environment_uid: UUID, user_uid: UUID) -> TrustedActorFacts:
        team_uids = frozenset(
            self.session.scalars(
                select(ApplicationTeam.uid)
                .join(ApplicationTeamMember, ApplicationTeamMember.team_uid == ApplicationTeam.uid)
                .where(
                    ApplicationTeam.is_active.is_(True), ApplicationTeamMember.user_uid == user_uid
                )
            )
        )
        return TrustedActorFacts(
            user_uid=user_uid,
            environment_uid=environment_uid,
            user_active=True,
            active_team_uids=team_uids,
        )
