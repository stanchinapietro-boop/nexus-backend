from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db import get_db
from app.event_series import EventSeries, Occurrence, PersonalEvent
from app.main import app

SERIES = "/api/life/event-series"
EVENTS = "/api/life/events"


@pytest.fixture
def calendar_db(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "calendar.db"))
    PersonalEvent.__table__.create(engine)

    def override():
        with Session(engine, expire_on_commit=False) as db:
            yield db

    app.dependency_overrides[get_db] = override
    try:
        yield TestClient(app), engine
    finally:
        app.dependency_overrides.pop(get_db)
        engine.dispose()


@pytest.fixture
def client(calendar_db):
    c, engine = calendar_db
    EventSeries.__table__.create(engine)
    Occurrence.__table__.create(engine)
    return c


def weekly(**changes):
    return {"id": str(uuid4()), "timezone": "Europe/Rome", "frequency": "weekly",
            "until": "2027-04-04", "event": {"title": "Allenamento", "starts_at": "2027-03-21T08:00:00Z",
                                          "ends_at": "2027-03-21T09:00:00Z"}} | changes


def edit(c, event_id, scope, **changes):
    url = f"{SERIES}/occurrences/{event_id}"
    snapshot = c.get(url + "/edit").json()
    event = snapshot["event"]
    assert event.pop("id") == event_id
    return url, {"revision": snapshot["revision"], "scope": scope, "event": event | changes}


def test_legacy_db_keeps_single_events(calendar_db):
    c, _ = calendar_db
    assert c.get(SERIES + "/capabilities").json() == {"available": False}
    assert c.post(SERIES, json=weekly()).status_code == 503
    assert c.get(SERIES + "/occurrences/1/edit").status_code == 503
    event = weekly()["event"]
    assert c.post(EVENTS, json=event).status_code == 201
    assert c.put(EVENTS + "/1", json=event | {"title": "Aggiornato"}).json()["title"] == "Aggiornato"


def test_until_inclusive_in_series_zone_and_idempotent(client):
    body = weekly(event={"title": "Notte", "starts_at": "2027-03-20T23:15:00Z"})
    items = client.post(SERIES, json=body).json()
    assert [r["starts_at"] for r in items] == [
        "2027-03-20T23:15:00Z", "2027-03-27T23:15:00Z", "2027-04-03T22:15:00Z"]
    assert client.post(SERIES, json=body).json() == items
    assert client.post(SERIES, json=body | {"until": "2027-04-11"}).status_code == 409
    for opts in ({"until": "2027-03-23"}, {"until": "2032-01-01"}, {"occurrences": 2}, {"until": None}):
        assert client.post(SERIES, json=weekly(**opts)).status_code == 422
    assert len(client.get(EVENTS).json()) == 3


def test_edit_scopes_keep_ids_and_exceptions(client):
    first, second, third = client.post(SERIES, json=weekly()).json()
    url, payload = edit(client, second["id"], "single", location="Sala A")
    assert client.put(url, json=payload).json() == [second | {"location": "Sala A"}]
    url, payload = edit(client, second["id"], "following", title="Palestra")
    assert len(client.put(url, json=payload).json()) == 2
    assert client.get(EVENTS).json() == [
        first, second | {"location": "Sala A", "title": "Palestra"}, third | {"title": "Palestra"}]
    url, payload = edit(client, second["id"], "all",
                        starts_at="2027-03-28T08:30:00Z", ends_at="2027-03-28T10:00:00Z")
    items = client.put(url, json=payload).json()
    assert [r["id"] for r in items] == [first["id"], second["id"], third["id"]]
    assert [r["starts_at"] for r in items] == [
        "2027-03-21T09:30:00Z", "2027-03-28T08:30:00Z", "2027-04-04T08:30:00Z"]
    assert [r["ends_at"][11:16] for r in items] == ["11:00", "10:00", "10:00"]
    assert [r["location"] for r in items] == ["", "Sala A", ""]
    assert [r["title"] for r in items] == ["Allenamento", "Palestra", "Palestra"]
    assert client.put(url, json=payload).status_code == 409
    assert client.get(EVENTS).json() == items


def test_invalid_local_time_and_collision_rollback(client):
    gap = {"title": "Ora legale", "starts_at": "2027-03-21T01:30:00Z", "ends_at": None}
    assert client.post(SERIES, json=weekly(event=gap)).status_code == 422
    rows = client.post(SERIES, json=weekly()).json()
    url, payload = edit(client, rows[0]["id"], "all", **gap)
    assert client.put(url, json=payload).status_code == 422
    assert client.get(EVENTS).json() == rows
    url, payload = edit(client, rows[0]["id"], "single", starts_at=rows[1]["starts_at"], ends_at=None)
    assert client.put(url, json=payload).status_code == 422
    assert client.get(EVENTS).json() == rows


def test_concurrent_updates_and_deleted_occurrence(client):
    rows = client.post(SERIES, json=weekly()).json()
    def update(args):
        url, payload = args
        return client.put(url, json=payload).status_code
    urls = [edit(client, rows[i]["id"], "all", title=f"Turno {i}") for i in range(2)]
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(update, urls)) == [200, 409]
    assert len({r["title"] for r in client.get(EVENTS).json()}) == 1
    url, payload = edit(client, rows[0]["id"], "all", location="Casa")
    assert client.delete(f"{EVENTS}/{rows[1]['id']}").status_code == 204
    assert client.put(url, json=payload).status_code == 409
    assert client.get(url + "/edit").json()["total"] == 2
    url, payload = edit(client, rows[0]["id"], "all", location="Casa")
    assert len(client.put(url, json=payload).json()) == 2
    assert len(client.get(EVENTS).json()) == 2
