"""The identity this API admitted for a request, so a client can check it is the right user."""
from fastapi import APIRouter, Depends, Request

from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
from metatables.api.backend.integrations.platform_principals import describe_user, readable_teams

router = APIRouter(tags=["Runtime"])


@router.get("/caller/")
def admitted_caller(request: Request, caller: AdmittedCaller = Depends(admit_request)):
    """Who this request runs as: the User, Teams and admin flag the API admitted, named
    through the platform directory as that User sees it.

    Hosted, the identity comes from the platform-signed caller assertion (ADR 0017),
    and the Teams are those MetaTables grants name that the caller belongs to (SDK
    #225); Local and developer runtimes admit the developer's own SDK session.
    """
    config = request.app.state.runtime.config
    user = describe_user(caller.user_uid)
    team_uids = sorted(caller.active_team_uids, key=str)
    teams, _ = readable_teams(team_uids)
    return {
        "user_uid": str(caller.user_uid),
        "name": user["name"] if user else None,
        "email": user["email"] if user else None,
        "identity_type": user["identity_type"] if user else None,
        "is_admin": caller.is_admin,
        "teams": [{"uid": str(uid), "name": teams[uid]["name"] if uid in teams else None} for uid in team_uids],
        "identified_by": "local_sdk_session" if config.local_mode
        else "developer_sdk_session" if config.developer_mode else "caller_assertion",
    }
