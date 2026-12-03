from concurrent.futures import ThreadPoolExecutor
from datetime import date
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

from app.db import Base, get_db
from app.inbox import init_local_schema
from app.main import app


@pytest.fixture
def planner_client(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "inbox-test.db"),
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    init_local_schema(engine)
    from app.planner import init_local_schema as planner_schema
    planner_schema(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)

    def override():
        with session() as db:
            yield db

    previous = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = override
    try:
        yield TestClient(app), engine
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = previous
        engine.dispose()



def test_volley_metrics_require_opt_in_and_count_each_observation_once(planner_client, monkeypatch):
    c, _ = planner_client
    workout = c.post("/api/life/workouts", json={
        "name": "Allenamento", "day": "2026-11-26", "sport": "Pallavolo"
    }).json()["id"]
    path = f"/api/life/volley/{workout}/metrics"
    observation = {"id": str(uuid4()), "skill": "serve", "attempts": 10, "successful": 8}
    monkeypatch.delenv("NEXUS_VOLLEY_METRICS", raising=False)
    assert c.get("/api/life/volley/capabilities").json() == {"metrics": False}
    assert c.post(path, json=observation).status_code == 404
    monkeypatch.setenv("NEXUS_VOLLEY_METRICS", "1")
    assert c.get(path).json() == []
    expected = [{"skill": "serve", "attempts": 10, "successful": 8}]
    for _ in range(2):
        assert c.post(path, json=observation).json() == expected
    assert c.post(path, json={**observation, "successful": 9}).status_code == 409
    assert c.post(path, json={**observation, "successful": 11}).status_code == 422
    assert c.get(path).json() == expected
    another = c.post("/api/life/workouts", json={
        "name": "Corsa", "day": "2026-11-26", "sport": "Corsa"
    }).json()["id"]
    assert c.get(f"/api/life/volley/{another}/metrics").status_code == 404


def test_release_analysis_rules_and_model_catalog(planner_client, monkeypatch):
    import httpx
    from datetime import datetime, timedelta, timezone
    client, _ = planner_client
    base = "/api/life/volley"
    query = base + "/analysis?end=2026-11-28&days=7"
    monkeypatch.delenv("NEXUS_VOLLEY_METRICS", raising=False)
    assert client.get(query).status_code == 404
    monkeypatch.setenv("NEXUS_VOLLEY_METRICS", "1")
    assert client.get(query).json() == []
    for day, attempts, wins in [("2026-11-15", 10, 4), ("2026-11-21", 20, 10),
                                ("2026-11-22", 10, 8), ("2026-11-28", 2, 1), ("2026-11-29", 1, 0)]:
        workout = client.post("/api/life/workouts", json={"name":"Sessione", "day":day,"sport":"Volley"}).json()
        assert client.post(f"{base}/{workout['id']}/metrics", json={"id":str(uuid4()),"skill":"serve",
                           "attempts":attempts,"successful":wins}).is_success
    assert client.get(query).json() == [
        dict(skill="serve", attempts=30, successful=14, sessions=2, current=False),
        dict(skill="serve", attempts=12, successful=9, sessions=2, current=True)]
    now = datetime.now(timezone.utc)
    for minutes,category in [(2,"sport"),(15,"sport"),(4,"scuola")]:
        assert client.post("/api/life/events",json={"title":f"E{minutes}","category":category,
                           "starts_at":(now+timedelta(minutes=minutes)).isoformat()}).is_success
    path="/api/automations/calendar-reminder/matches"
    assert [m["title"] for m in client.get(path,params={"lead_minutes":10,"category":"sport"}).json()]==["E2"]
    assert client.get(path,params={"lead_minutes":0}).status_code==422
    assert client.get("/api/automations").json()["runs"]==[]
    monkeypatch.delenv("NEXUS_AI_MODEL",raising=False)
    assert client.get("/api/planner/assistant/connection").status_code==503
    monkeypatch.setenv("NEXUS_AI_MODEL","nexus-test")
    monkeypatch.setenv("NEXUS_AI_BASE_URL","https://provider.invalid/v1")
    monkeypatch.setenv("NEXUS_AI_TOKEN","test-only")
    async def catalog(self,url,headers):
        assert url=="https://provider.invalid/v1/models" and headers=={"Authorization":"Bearer test-only"}
        return httpx.Response(200,json={"data":[{"id":"nexus-test"}]},request=httpx.Request("GET",url))
    monkeypatch.setattr(httpx.AsyncClient,"get",catalog)
    assert client.get("/api/planner/assistant/connection").json()=={"listed":True}
    monkeypatch.setenv("NEXUS_AI_MODEL","missing")
    assert client.get("/api/planner/assistant/connection").json()=={"listed":False}


def test_layout_bounds(planner_client):
    client, _ = planner_client
    for bad in [{"quickActions":["new-note","new-note"]},{"quickActions":["other"]},{"widgetSettings":{"chart":{"refreshSeconds":1}}}, {"widgetSettings":{"chart":{"chartStyle":"other"}}}, {"dashboardSizes":{"notes":"grid:13:120"}}, {"dashboardSizes":{"notes":"grid:1:111"}},
                {"visual":{"wallpaper":"https://example.invalid/photo"}}, {"cardLayouts":{"analytics":[
                        {"id":"one","wide":True,"visible":False}]*2}}]:
        assert client.patch("/api/sync/preferences",json={"version":0,"patch":bad}).status_code==422


def test_dependencies_reject_cycles_and_lost_updates(planner_client):
    c, _ = planner_client
    def put(key, dependencies, version=0):
        return c.put("/api/planner/placements/"+key,json={"dependencies":dependencies,"version":version,"energy":"alta","context":"scuola"})
    assert put("school-2", ["school-1"]).status_code == 200
    assert put("school-3", ["school-2"]).status_code == 200
    assert put("school-1", ["school-3"]).status_code == 422
    assert put("school-2", []).status_code == 409
    assert put("school-2", [],1).status_code == 200


def test_focus_notification_is_atomic_and_single(planner_client):
    c, _ = planner_client
    f=c.post("/api/planner/focus",json={"source_key":"school-1","target_minutes":5}).json()
    path="/api/planner/focus/"+str(f["id"])+"/complete"
    assert c.post(path).status_code == 200
    assert c.post(path).status_code == 409
    notices=c.get("/api/notifications").json()
    assert sum(n["title"]=="Sessione focus conclusa" for n in notices)==1


def test_calendar_deletion_removes_block_metadata(planner_client):
    c, engine = planner_client
    b=c.post("/api/planner/blocks",json={"title":"Studio","starts_at":"2026-11-19T17:00:00+01:00","ends_at":"2026-11-19T18:00:00+01:00"})
    assert b.status_code==201,b.text
    assert c.delete("/api/life/events/"+str(b.json()["event_id"])).status_code==204
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM planner_event_links").scalar_one()==0


def test_routine_order_preserves_completion(planner_client):
    c, _=planner_client
    rid=c.post("/api/life/routines",json={"name":"Sera"}).json()["id"]
    url=f"/api/life/routines/{rid}"
    a,b=[c.post(url+"/steps",json={"title":t,"duration_minutes":10}).json()["id"] for t in ("Leggi","Ripassa")]
    assert c.post(url+f"/complete?step_id={a}").status_code==200
    assert c.put(url+"/order",json={"expected":[a,b],"ordered":[b,b]}).status_code==422
    assert c.put(url+"/order",json={"expected":[a,b],"ordered":[b,a]}).status_code==204
    assert c.put(url+"/order",json={"expected":[a,b],"ordered":[a,b]}).status_code==409
    data=c.get("/api/life/routines").json()[0]
    assert [r["id"] for r in data["steps"]]==[b,a] and data["completed_steps"]==[a]

def test_assistant_sends_only_approved_context(planner_client, monkeypatch):
    import httpx
    from datetime import date
    c, _ = planner_client
    monkeypatch.delenv("NEXUS_AI_MODEL", raising=False)
    assert c.get("/api/planner/assistant/status").json() == {"configured": False}
    monkeypatch.setenv("NEXUS_AI_BASE_URL","https://provider.invalid/v1")
    monkeypatch.setenv("NEXUS_AI_MODEL","test-model")
    assert c.get("/api/planner/assistant/status").json() == {"configured": True}
    monkeypatch.setenv("NEXUS_DESKTOP_AI_ENABLED","1")
    sent=[]
    class Provider:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self,*args): pass
        async def post(self,url,headers,json):
            sent.append(json)
            return httpx.Response(200,request=httpx.Request("POST",url),json={"choices":[{"message":{"content":"Preparare il capitolo."}}]})
    monkeypatch.setattr(httpx,"AsyncClient",Provider)
    body={"consent":False,"day":date.today().isoformat(),"question":"Come mi organizzo?",
          "items":[{"title":"Preparare il capitolo","source":"Academic"}]}
    assert c.post("/api/planner/assistant",json=body).status_code==422 and not sent
    body["consent"]=True
    result=c.post("/api/planner/assistant",json=body)
    assert result.json()=={"answer":"Preparare il capitolo."}
    assert len(sent)==1 and sent[0]["model"]=="test-model"
    import json
    approved=json.loads(sent[0]["messages"][1]["content"])
    assert approved["items"]==[{"title":"Preparare il capitolo","source":"Academic","due":None}]
    assert c.get("/api/planner/days/"+body["day"]).json()["version"]==0


def test_analytics_preserves_local_dates_at_dst_boundary(planner_client):
    from datetime import datetime
    from sqlalchemy.orm import Session
    from app.models import Note
    c, engine = planner_client
    with Session(engine) as db:
        for stamp in ("2026-03-22T22:59:59+00:00", "2026-03-22T23:00:00+00:00",
                      "2026-03-29T21:59:59+00:00", "2026-03-29T22:00:00+00:00"):
            db.add(Note(title="Verifica intervallo", created_at=datetime.fromisoformat(stamp)))
        db.commit()
    params = {"end": "2026-03-29", "days": 7, "zone": "Europe/Rome"}
    response = c.get("/api/analytics", params=params)
    assert response.status_code == 200
    data = response.json()
    assert data["current"] == {"start":"2026-03-23", "end":"2026-03-29",
                               "notes":2, "events":0, "study":0, "workouts":0, "projects_due":0,
                               "projects_completed":0, "transactions":0, "income_cents":0, "expense_cents":0}
    assert data["previous"]["notes"] == 1
    daily = c.get("/api/analytics/daily", params=params | {"source":"notes"}).json()
    assert len(daily) == 7 and sum(point["count"] for point in daily) == 2
    assert daily[0] == {"day":"2026-03-23", "count":1} and daily[-1] == {"day":"2026-03-29", "count":1}
    assert c.get("/api/analytics/daily", params=params | {"source":"projects","days":30}).status_code == 200
    assert c.get("/api/analytics/daily", params=params | {"source":"other"}).status_code == 422
    for override in ({"days":9}, {"zone":"Atlantis/Invalid"}, {"end":"9999-12-31"}):
        assert c.get("/api/analytics", params=params | override).status_code == 422


def test_analytics_reports_recorded_money_deadlines_and_workout_weeks(planner_client):
    c, _ = planner_client
    account = c.post("/api/finance/accounts", json={"name":"Test"}).json()["id"]
    for kind, cents, day in [("income", 20123, "2026-04-01"), ("expense", 321, "2026-04-07"),
                             ("expense", 999, "2026-03-31"), ("expense", 555, "2026-04-08")]:
        assert c.post("/api/finance/transactions", json={"type":kind, "amount_cents":cents,
                      "day":day, "account_id":account}).status_code == 201
    for day, status in [("2026-04-01", "completed"), ("2026-04-06", "active"), (None, "idea")]:
        assert c.post("/api/projects", json={"title":"Progetto", "target_date":day, "status":status}).status_code == 201
    for day in ("2026-04-01", "2026-03-31"):
        assert c.post("/api/life/workouts", json={"name":"Test", "sport":"Volley", "day":day}).status_code == 201
    report = c.get("/api/analytics", params={"end":"2026-04-07"}).json()
    current = report["current"]
    assert (current["transactions"], current["income_cents"], current["expense_cents"]) == (2, 20123, 321)
    assert (current["projects_due"], current["projects_completed"]) == (2, 1)
    assert report["previous"]["expense_cents"] == 999
    found = c.get("/api/search", params={"q":"Volley"}).json()["results"]
    assert len(found) == 2 and all(r["to"] == f"/health?allenamento={r['id']}" for r in found)
    assert [w["planned"] for w in report["workout_weeks"]] == [0, 0, 0, 1, 1]
    assert report["workout_weeks"][-1] == {"start":"2026-04-01", "end":"2026-04-07", "planned":1, "completed":0}


@pytest.mark.parametrize("url", ["http://provider.invalid/v1", "https://user@provider.invalid",
                                  "https://provider.invalid/?token=example", "https://provider.invalid:bad"])
def test_invalid_ai_endpoint_is_unconfigured(planner_client, monkeypatch, url):
    monkeypatch.setenv("NEXUS_AI_BASE_URL", url)
    monkeypatch.setenv("NEXUS_AI_MODEL", "test-model")
    assert planner_client[0].get("/api/planner/assistant/status").json() == {"configured": False}


def test_project_board_moves_only_status_and_rejects_stale_move(planner_client):
    c, _ = planner_client
    project = c.post("/api/projects", json={"title":"Prova", "milestone":"Consegna", "progress":45}).json()
    path = f"/api/projects/{project['id']}/status"
    moved = c.patch(path, json={"expected":"idea", "status":"active"})
    assert moved.status_code == 200
    assert moved.json()["milestone"] == "Consegna" and moved.json()["progress"] == 45
    assert c.patch(path, json={"expected":"idea", "status":"paused"}).status_code == 409
    assert c.patch(path, json={"expected":"active", "status":"completed"}).json()["progress"] == 100


def test_graph_resolves_note_references_and_omits_missing_records(planner_client):
    c, _ = planner_client
    target = c.post("/api/notes", json={"title":"Verbale", "content":""}).json()
    project = c.post("/api/projects", json={"title":"Prototipo"}).json()
    refs = f"[[nota:{target['id']}]] [[progetto:{project['id']}]] [[nota:987654321]] [[nota:{target['id']}]]"
    c.post("/api/notes", json={"title":"Sintesi", "content":refs})
    page = c.get("/api/graph", params={"relation":"note-links"}).json()
    assert sorted(e["destination"]["title"] for e in page["connections"]) == ["Prototipo","Verbale"]
    filtered = c.get("/api/graph", params={"relation":"note-links","q":"verbale"}).json()
    assert len(filtered["connections"]) == 1
    assert filtered["connections"][0]["destination"]["path"] == f"/knowledge?nota={target['id']}"

def test_calendar_links_validate_targets_and_reject_stale_changes(planner_client):
    c, _ = planner_client
    event = c.post("/api/life/events", json={"title":"Studio", "starts_at":"2026-12-01T10:00:00Z"}).json()["id"]
    project = c.post("/api/projects", json={"title":"Lingue"}).json()["id"]
    task = c.post("/api/academic/tasks", json={"title":"Verbi"}).json()["id"]
    path = f"/api/planner/events/{event}/references"
    before = c.get(path).json()
    after = {"project_id":project, "source_key":f"school-{task}"}
    assert c.get("/api/planner/projects/linked-task-count").json() == {"count":0}
    assert c.put(path, json={"expected":before, "references":after}).json() == after
    assert c.get("/api/planner/projects/linked-task-count").json() == {"count":1}
    assert c.get(path).json() == after
    assert c.put(path, json={"expected":before, "references":after}).status_code == 200
    assert c.put(path, json={"expected":before, "references":{"source_key":None}}).status_code == 409
    assert c.put(path, json={"expected":after, "references":{"source_key":"school-9999999"}}).status_code == 422
    graph = c.get("/api/graph?relation=project-blocks").json()["connections"]
    assert graph[0]["destination"]["path"] == f"/projects?id={project}"

def test_graph_connects_calendar_notes_and_planner_goals(planner_client):
    c, _ = planner_client
    project = c.post("/api/projects", json={"title":"Torneo"}).json()["id"]
    goal = c.post("/api/life/goals", json={"title":"Finale"}).json()["id"]
    task = c.post("/api/academic/tasks", json={"title":"Preparazione"}).json()["id"]
    event = c.post("/api/life/events", json={"title":"Ritrovo","starts_at":"2030-01-08T10:00:00Z"}).json()["id"]
    assert c.put(f"/api/planner/placements/project-{project}", json={"version":0, "goal_id":goal}).status_code == 200
    assert c.put(f"/api/planner/events/{event}/references", json={"expected":{}, "references":{"source_key":f"school-{task}"}}).status_code == 200
    for relation, term, source, destination, cursor in [
        ("task-blocks", "preparazione", f"/calendar?evento={event}", f"/academic?sezione=activities&attivita={task}", event),
        ("project-goals", "finale", f"/projects?id={project}", f"/goals?obiettivo={goal}", project),
    ]:
        path = "/api/graph"
        edge, = c.get(path, params={"relation":relation, "q":term}).json()["connections"]
        assert (edge["origin"]["path"], edge["destination"]["path"]) == (source, destination)
        assert not c.get(path, params={"relation":relation, "before":cursor}).json()["connections"]
        assert not c.get(path, params={"relation":relation, "q":"%"}).json()["connections"]
    refs = f"[[evento:{event}]] [[obiettivo:{goal}]] [[evento:{event}]] [[obiettivo:987654321]]"
    assert c.post("/api/notes", json={"title":"Programma", "content":refs}).status_code == 201
    notes = "/api/graph?relation=note-links"
    assert {e["destination"]["path"] for e in c.get(notes).json()["connections"]} == {
        f"/calendar?evento={event}", f"/goals?obiettivo={goal}"}
    assert c.delete(f"/api/life/events/{event}").status_code == 204
    assert [e["destination"]["title"] for e in c.get(notes).json()["connections"]] == ["Finale"]


def test_project_agenda_period_boundary_pagination_and_isolation(planner_client):
    c, _ = planner_client
    project = c.post("/api/projects", json={"title":"Archivio"}).json()["id"]
    other = c.post("/api/projects", json={"title":"Altro"}).json()["id"]
    stamp = "2027-01-01T10:00:00Z"
    def link_event(title, date, owner):
        event = c.post("/api/life/events", json={"title":title,"starts_at":date}).json()["id"]
        assert c.put(f"/api/planner/events/{event}/references", json={
            "expected":{}, "references":{"project_id":owner}
        }).status_code == 200
        return event
    past = link_event("Passato", "2026-12-31T23:00:00Z", project)
    link_event("Privato altro progetto", stamp, other)
    upcoming = [link_event(f"Incontro {n}", stamp, project) for n in range(13)]
    path = f"/api/planner/projects/{project}/agenda"
    args = {"anchor":stamp, "period":"upcoming"}
    first = c.get(path, params=args).json()
    last = c.get(path, params={**args,"offset":12}).json()
    assert [row["id"] for row in first["events"]+last["events"]] == upcoming
    assert first["has_more"] and not last["has_more"]
    assert [row["id"] for row in c.get(path, params={**args,"period":"history"}).json()["events"]] == [past]
    assert c.get(path, params={**args,"anchor":"2027-01-01T10:00:00"}).status_code == 422
    assert c.get("/api/planner/projects/999999/agenda", params=args).status_code == 404


def test_event_series_round_trip_dst_month_end_and_retry(planner_client):
    c, _ = planner_client
    path = "/api/life/event-series"
    assert c.get(path+"/capabilities").json() == {"available":True}
    seed = {"id":str(uuid4()), "event":{"title":"Allenamento", "starts_at":"2027-03-21T09:00:00+01:00",
            "ends_at":"2027-03-21T10:00:00+01:00"}, "frequency":"weekly", "timezone":"Europe/Rome", "occurrences":3}
    result = c.post(path,json=seed)
    assert result.status_code == 201
    events = result.json()
    assert [row["starts_at"] for row in events] == ["2027-03-21T08:00:00Z","2027-03-28T07:00:00Z","2027-04-04T07:00:00Z"]
    assert events[1]["ends_at"] == "2027-03-28T08:00:00Z"
    assert c.post(path,json=seed).json() == events
    assert c.post(path,json=seed | {"occurrences":2}).status_code == 409
    assert len(c.get("/api/life/events").json()) == 3
    assert c.get(path+f"/occurrences/{events[1]['id']}").json() == {
        "frequency":"weekly","timezone":"Europe/Rome","position":2,"occurrences":3}
    monthly = seed | {"id":str(uuid4()),"event":{"title":"Mese", "starts_at":"2028-01-31T08:00:00Z"},"frequency":"monthly"}
    assert [r["starts_at"][:10] for r in c.post(path,json=monthly).json()] == ["2028-01-31","2028-02-29","2028-03-31"]
    for changes in ({"timezone":"Invalid/Zone"},{"occurrences":200},{"frequency":"yearly"}):
        assert c.post(path,json=seed | changes).status_code == 422
    assert len(c.get("/api/life/events").json()) == 6
