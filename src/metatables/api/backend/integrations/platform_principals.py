"""Platform directory access exclusively through supported SDK models."""
import logging
from uuid import UUID

from mainsequence.client.models_user import Team, User

logger = logging.getLogger(__name__)


class PrincipalUnavailable(ValueError):
    pass


def validate_principal(kind, uid):
    try:
        model = User if kind == "user" else Team
        value = model.get_by_uid(str(uid))
        if UUID(str(value.uid)) != uid or value.is_active is not True:
            raise ValueError
        return value
    except Exception as exc:
        raise PrincipalUnavailable("Principal is unavailable in the platform directory.") from exc


def directory_candidates():
    # Platform visibility still applies to these ordinary SDK resource calls.
    # Directory failure must never authorize submitted principals.
    try:
        users = list(User.filter())
        teams = list(Team.filter(is_active=True))
        return ([{"uid": str(u.uid), "name": " ".join(filter(None, [getattr(u, "first_name", None), getattr(u, "last_name", None)])).strip() or u.username or u.email or "Unavailable user", "email": u.email}
                 for u in users if u.is_active],
                [{"uid": str(t.uid), "name": t.name} for t in teams if t.is_active])
    except Exception:
        logger.exception("Platform principal directory is unavailable")
        return [], []
