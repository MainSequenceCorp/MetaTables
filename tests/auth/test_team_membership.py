"""Only the teams MetaTables grants name are asked about (SDK #225)."""

from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from metatables.api.app.auth import team_membership
from metatables.api.app.runtime import RuntimeConfig, RuntimeState
from metatables.api.backend.persistence.models import Base, Namespace, NamespaceGrant


def test_grant_teams_are_read_once_and_again_after_a_local_grant_change(monkeypatch):
    from metatables.api.app.auth import local_actor

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    monkeypatch.setattr(local_actor, "active_catalog_factory", lambda app: factory)
    namespace, first, second = uuid4(), uuid4(), uuid4()
    with factory() as session:
        session.add(Namespace(uid=namespace, data_source_uid=uuid4(), name="shared"))
        session.flush()
        session.add(NamespaceGrant(namespace_uid=namespace, principal_kind="team", principal_uid=first,
                                    access_level="data_viewer"))
        session.add(NamespaceGrant(namespace_uid=namespace, principal_kind="user", principal_uid=uuid4(),
                                    access_level="data_viewer"))
        session.commit()
    reads = []
    event.listen(engine, "before_cursor_execute",
                 lambda connection, cursor, statement, *args: reads.append(statement) if "UNION" in statement else None)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        runtime=RuntimeState(config=RuntimeConfig(local_mode=False)))))
    assert team_membership.grant_teams(request) == {str(first)}
    assert team_membership.grant_teams(request) == {str(first)}
    assert len(reads) == 1
    with Session(engine) as session:
        session.add(NamespaceGrant(namespace_uid=namespace, principal_kind="team", principal_uid=second,
                                    access_level="data_viewer"))
        session.commit()
    # The pod that wrote a grant sees it at once; other pods within GRANT_TEAMS_SECONDS.
    assert team_membership.grant_teams(request) == {str(first), str(second)}
    assert len(reads) == 2


def test_a_fresh_check_asks_about_teams_granted_on_another_pod(monkeypatch):
    """A grant written by another pod never bumps this pod's generation (#81)."""
    from sqlalchemy import insert

    from metatables.api.app.auth import local_actor

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    monkeypatch.setattr(local_actor, "active_catalog_factory", lambda app: factory)
    namespace, first, second = uuid4(), uuid4(), uuid4()
    with factory() as session:
        session.add(Namespace(uid=namespace, data_source_uid=uuid4(), name="shared"))
        session.flush()
        session.add(NamespaceGrant(namespace_uid=namespace, principal_kind="team", principal_uid=first,
                                    access_level="editor"))
        session.commit()
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        runtime=RuntimeState(config=RuntimeConfig(local_mode=False)))))
    asked = []

    class Caller:
        def in_teams(self, teams, *, max_age_seconds=None):
            asked.append((frozenset(teams), max_age_seconds))
            return set(teams)

    check = team_membership.team_checker(request, Caller())
    assert check(None) == {first}
    # Another pod grants a team: plain SQL, so this process sees no ORM commit.
    with engine.begin() as connection:
        connection.execute(insert(NamespaceGrant).values(
            uid=uuid4(), namespace_uid=namespace, principal_kind="team", principal_uid=second,
            access_level="editor"))
    assert check(None) == {first}  # Cached for up to GRANT_TEAMS_SECONDS.
    assert check(0) == {first, second}
    assert check(0) == {first, second}
    assert [age for _, age in asked] == [None, None, 0]  # One fresh question per request.
    assert asked[-1][0] == {str(first), str(second)}
    # The fresh read refreshed this pod's copy for later requests too.
    assert team_membership.team_checker(request, Caller())(None) == {first, second}


def test_no_catalog_means_no_membership_question(monkeypatch):
    from metatables.api.app.auth import local_actor

    monkeypatch.setattr(local_actor, "active_catalog_factory", lambda app: None)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        runtime=RuntimeState(config=RuntimeConfig(local_mode=False)))))

    class Caller:
        def in_teams(self, teams, *, max_age_seconds=None):
            raise AssertionError("No grant names a team, so nothing is asked.")

    assert team_membership.team_checker(request, Caller())(None) == frozenset()
