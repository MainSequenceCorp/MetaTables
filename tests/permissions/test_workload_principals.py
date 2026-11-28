"""Principals are read as the caller sees them (ADR 0002): people, Teams and workload Users."""
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mainsequence.client.models_user import Team, User

from metatables.api.backend.integrations import platform_principals as principals


def workload(uid, *, job=None, release=None, agent=None, active=True, managed=None, name=None):
    """A workload User row. ``workload_name`` is set only when the caller can view the workload."""
    return User.model_validate({"uid": str(uid), "identity_type": "workload", "is_active": active,
                                "job_uid": job and str(job), "resource_release_uid": release and str(release),
                                "agent_uid": agent and str(agent), "managed_by_caller": managed,
                                "workload_name": name})


def person(uid, *, active=True):
    """A person in the directory representation."""
    return User.model_validate({"uid": str(uid), "username": "ana", "email": "ana@example.test",
                                "first_name": "Ana", "last_name": "Diaz", "is_active": active})


def team(uid, *, members=(), workloads=()):
    """A Team row: people carry the directory fields, workload members never a username or email."""
    people = [{"uid": str(m), "username": "m", "email": "m@example.test", "first_name": "", "last_name": "",
               "member_kind": "person"} for m in members]
    workload_members = [{"uid": str(w), "identity_type": "workload", "is_active": True, "job_uid": str(uuid4()),
                         "workload_name": None, "member_kind": "workload"} for w in workloads]
    return Team.model_validate({"uid": str(uid), "name": "Research", "description": "", "is_active": True,
                                "member_count": len(people) + len(workload_members),
                                "members": people + workload_members})


@pytest.fixture
def directory(monkeypatch):
    rows = {"people": [], "workloads": [], "teams": [], "filters": []}

    def users(cls, max_items=None, **filters):
        rows["filters"].append(("users", max_items, filters))
        return iter(rows["workloads"] if filters.get("identity_type") == "workload" else rows["people"])

    def teams(cls, max_items=None, **filters):
        rows["filters"].append(("teams", max_items, filters))
        return iter(rows["teams"])

    monkeypatch.setattr(User, "iter_filter", classmethod(users))
    monkeypatch.setattr(Team, "iter_filter", classmethod(teams))
    return rows


def test_hosted_reads_are_made_as_the_caller_and_local_reads_are_not(platform_caller_assertions, monkeypatch):
    """Inside a hosted request every directory read passes the SDK's ``as_caller=True``."""
    from mainsequence.server.fastapi import install_request_identity

    uid, reads = uuid4(), []

    def read(cls, value, **options):
        reads.append(options)
        return person(uid)

    monkeypatch.setattr(User, "get_by_uid", classmethod(read))
    app = FastAPI()

    @app.get("/probe")
    def probe():
        return {"found": principals.describe_user(uid) is not None}

    install_request_identity(app)
    assertion = platform_caller_assertions.sign(uuid4())
    with TestClient(app) as client:
        response = client.get("/probe", headers={platform_caller_assertions.header: assertion})
    assert response.status_code == 200, response.text
    assert response.json() == {"found": True}
    # No request identity: Local and developer runtimes read with their own session.
    assert principals.describe_user(uid) is not None
    assert reads == [{"as_caller": True}, {}]


def test_a_workload_user_is_validated_like_a_person(monkeypatch):
    uid = uuid4()
    rows = {str(uid): workload(uid, job=uuid4(), managed=True)}
    monkeypatch.setattr(User, "get_by_uid", classmethod(lambda cls, value: rows[value]))
    assert principals.validate_principal("user", uid).managed_by_caller is True
    rows[str(uid)] = workload(uid, job=uuid4(), active=False)  # Its workload was deleted.
    with pytest.raises(principals.PrincipalUnavailable):
        principals.validate_principal("user", uid)


def test_managed_workloads_are_read_in_one_call_and_survive_deactivation(directory):
    """A namespace's creating workload stays managed after its workload is deleted."""
    mine, gone, other = uuid4(), uuid4(), uuid4()
    directory["workloads"] = [workload(mine, job=uuid4(), managed=True),
                              workload(gone, job=uuid4(), active=False, managed=True),
                              workload(other, job=uuid4(), managed=False)]
    assert principals.workloads_managed_by_caller([mine, gone, other]) == {mine, gone}
    assert directory["filters"] == [("users", None, {"uid__in": sorted(str(u) for u in (mine, gone, other)),
                                                     "identity_type": "workload"})]
    assert principals.workloads_managed_by_caller([]) == frozenset()
    assert len(directory["filters"]) == 1


def test_a_failed_managed_workload_read_grants_nothing(monkeypatch):
    def unavailable(cls, max_items=None, **filters):
        raise RuntimeError("platform down")

    monkeypatch.setattr(User, "iter_filter", classmethod(unavailable))
    assert principals.workloads_managed_by_caller([uuid4()]) == frozenset()


def test_candidates_list_people_teams_and_the_callers_workloads(directory):
    ana, own, job_workload, job, gone, research = uuid4(), uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    # The default list holds people and the caller's own row, here a workload.
    directory["people"] = [person(ana), workload(own, release=uuid4())]
    directory["workloads"] = [workload(own, release=uuid4()), workload(job_workload, job=job, managed=True),
                              workload(gone, job=uuid4(), active=False)]
    directory["teams"] = [team(research)]
    users, teams = principals.directory_candidates()
    by_uid = {user["uid"]: user for user in users}
    assert set(by_uid) == {str(ana), str(own), str(job_workload)}
    assert teams == [{"uid": str(research), "name": "Research"}]
    assert by_uid[str(ana)] == {"uid": str(ana), "name": "Ana Diaz", "email": "ana@example.test",
                                "identity_type": "person"}
    assert by_uid[str(job_workload)] == {"uid": str(job_workload), "name": f"Job {job} (workload)", "email": None,
                                         "identity_type": "workload", "managed_by_caller": True}


def test_a_platform_that_ignores_the_filter_adds_no_people_as_workloads(directory):
    ana = uuid4()
    directory["people"] = directory["workloads"] = [person(ana)]
    users, _ = principals.directory_candidates()
    assert [(user["uid"], user["identity_type"]) for user in users] == [(str(ana), "person")]


def test_search_finds_people_workloads_and_teams_with_a_bounded_result(directory):
    prices, rates, agent = uuid4(), uuid4(), uuid4()
    directory["workloads"] = [workload(prices, job=uuid4(), name="nightly-prices"),
                              workload(rates, release=uuid4(), agent=agent, name="nightly-rates agent")]
    users, teams = principals.search_principals("nightly")
    assert [(user["uid"], user["name"]) for user in users] == [
        (str(prices), "nightly-prices (Job workload)"), (str(rates), "nightly-rates agent (Agent workload)")]
    assert teams == []
    assert directory["filters"] == [
        ("users", principals.SEARCH_LIMIT, {"search": "nightly"}),
        ("users", principals.SEARCH_LIMIT, {"identity_type": "workload", "search": "nightly"}),
        ("teams", principals.SEARCH_LIMIT, {"is_active": True, "search": "nightly"}),
    ]


def test_granted_workloads_are_named_by_uid_even_when_they_cannot_be_listed(monkeypatch):
    agent_workload, agent, hidden_person, gone = uuid4(), uuid4(), uuid4(), uuid4()
    rows = {str(agent_workload): workload(agent_workload, release=uuid4(), agent=agent),
            str(gone): workload(gone, job=uuid4(), active=False)}

    def lookup(cls, value):
        if value not in rows:
            raise RuntimeError("404: not in the caller's directory")
        return rows[value]

    monkeypatch.setattr(User, "get_by_uid", classmethod(lookup))
    named = principals.granted_workload_candidates([agent_workload, hidden_person, gone])
    assert named == [{"uid": str(agent_workload), "name": f"Agent {agent} (workload)", "email": None,
                      "identity_type": "workload", "managed_by_caller": False}]


def test_team_members_come_from_the_teams_the_caller_can_see(monkeypatch):
    visible, hidden, member, worker = uuid4(), uuid4(), uuid4(), uuid4()

    def lookup(cls, value):
        if value != str(visible):
            raise RuntimeError("404: not in the caller's directory")
        return team(visible, members=[member], workloads=[worker])

    monkeypatch.setattr(Team, "get_by_uid", classmethod(lookup))
    members, unreadable = principals.team_member_uids([visible, hidden])
    assert members == {visible: {str(member), str(worker)}} and unreadable == [hidden]
