"""GET /caller/ echoes the identity the API admitted, named as that User sees it."""
from uuid import uuid4

from fastapi.testclient import TestClient

from metatables.api.app.auth.boundary import AdmittedCaller, admit_request
from metatables.api.app.main import create_app


def test_caller_names_the_admitted_user_and_teams(monkeypatch):
    user, team, hidden = uuid4(), uuid4(), uuid4()
    route = "metatables.api.app.routes.caller"
    monkeypatch.setattr(f"{route}.describe_user", lambda uid: {
        "uid": str(uid), "name": "Ada Lovelace", "email": "ada@example.com", "identity_type": "person"})
    monkeypatch.setattr(f"{route}.readable_teams", lambda uids: ({team: {"name": "ledger-development", "members": set()}}, [hidden]))
    app = create_app()
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(
        user, active_team_uids=frozenset({team, hidden}), is_admin=True)
    with TestClient(app) as http:
        body = http.get("/caller/").json()
    assert body["user_uid"] == str(user)
    assert (body["name"], body["email"], body["identity_type"], body["is_admin"]) == (
        "Ada Lovelace", "ada@example.com", "person", True)
    assert sorted((t["uid"], t["name"]) for t in body["teams"]) == sorted([
        (str(team), "ledger-development"), (str(hidden), None)])
    assert body["identified_by"] == "caller_assertion"


def test_caller_keeps_the_uid_when_the_directory_is_unavailable(monkeypatch):
    user = uuid4()
    monkeypatch.setattr("metatables.api.app.routes.caller.describe_user", lambda uid: None)
    monkeypatch.setattr("metatables.api.app.routes.caller.readable_teams", lambda uids: ({}, []))
    app = create_app()
    app.dependency_overrides[admit_request] = lambda: AdmittedCaller(user)
    with TestClient(app) as http:
        body = http.get("/caller/").json()
    assert (body["user_uid"], body["name"], body["teams"], body["is_admin"]) == (str(user), None, [], False)
