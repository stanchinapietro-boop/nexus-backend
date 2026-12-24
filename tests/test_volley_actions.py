from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from app.volley_actions import VolleyAction
from test_planner import planner_client

BASE = "/api/life/volley"


def workout(client, sport="Pallavolo"):
    row = client.post("/api/life/workouts", json={"name": "Turno", "day": "2026-12-11", "sport": sport})
    assert row.status_code == 201
    return f"{BASE}/{row.json()['id']}"


def action(**kwargs):
    return dict({"id": str(uuid4()), "skill": "receive", "outcome": "perfect", "player_role": "libero",
                 "x": 0, "y": 99, "set_number": 2, "rotation": 1, "speed_kmh": None, "rally": "receive_win"},
                **kwargs)


def test_combined_totals_replay_and_cross_workout_conflicts(planner_client, monkeypatch):
    client, _ = planner_client
    monkeypatch.setenv("NEXUS_VOLLEY_METRICS", "1")
    first, second = workout(client), workout(client, "Beach volley")
    assert client.get(BASE + "/capabilities").json() == {"metrics": True, "actions": True}
    assert client.get(first + "/actions").json() == []
    data = action()
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: client.post(first + "/actions", json=data), range(2)))
    assert [r.json() for r in results] == [data, data]
    assert client.post(second + "/actions", json=data).status_code == 409
    assert client.post(first + "/actions", json={**data, "x": 1}).status_code == 409
    assert client.get(first + "/actions").json() == [data]
    assert client.get(second + "/actions").json() == []
    assert client.post(second + "/actions", json=action(outcome="error", rally="receive_loss")).is_success
    for skill in ("set", "dig"):
        assert client.post(first + "/actions", json=action(skill=skill, outcome="neutral", rally=None)).is_success
    expected = [dict(skill="dig", attempts=1, successful=0), dict(skill="receive", attempts=11, successful=7),
                dict(skill="set", attempts=1, successful=0)]
    sample = dict(id=str(uuid4()), skill="receive", attempts=10, successful=6)
    assert client.post(first + "/metrics", json=sample).json() == expected
    assert client.get(first + "/metrics").json() == expected
    rows = client.get(BASE + "/analysis?end=2026-12-11&days=7").json()
    assert rows[1] == dict(skill="receive", attempts=12, successful=7, sessions=2, current=True)
    assert client.get(BASE + "/analysis?end=2026-12-10&days=7").json() == []


def test_incompatible_actions_and_legacy_database(planner_client, monkeypatch):
    client, engine = planner_client
    first = workout(client)
    monkeypatch.delenv("NEXUS_VOLLEY_METRICS", raising=False)
    assert client.post(first + "/actions", json=action()).status_code == 404
    monkeypatch.setenv("NEXUS_VOLLEY_METRICS", "1")
    assert client.get(workout(client, "Corsa") + "/actions").status_code == 404
    for invalid in [dict(x=-1), dict(y=100), dict(x=200), dict(y=2.3), dict(x=False),
                    dict(speed_kmh=70), dict(rotation=7), dict(set_number=0), dict(player_role="invalid"),
                    dict(outcome="blocked"), dict(skill="dig"), dict(rally="serve_win"), dict(outcome="error"),
                    dict(outcome="point", rally="receive_loss"), dict(forged=True)]:
        assert client.post(first + "/actions", json=action(**invalid)).status_code == 422
    assert client.get(first + "/actions").json() == []
    VolleyAction.__table__.drop(engine)  # Disposable SQLite fixture simulating schema 007.
    assert client.get(BASE + "/capabilities").json() == {"metrics": True, "actions": False}
    assert client.get(first + "/actions").status_code == 503
    assert client.post(first + "/actions", json=action()).status_code == 503
    sample = dict(id=str(uuid4()), skill="serve", attempts=3, successful=1)
    assert client.post(first + "/metrics", json=sample).json() == [dict(skill="serve", attempts=3, successful=1)]
    assert client.get(BASE + "/analysis?end=2026-12-12").json()[0]["attempts"] == 3
