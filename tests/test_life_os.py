"""Automazioni programmate, documenti, assistente, andamento e recupero accesso."""
import hashlib
import io
import json
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session

from app import ai, automation_engine as engine_module, documents, inbox, morning, planner, storage, webpush
from app.academic import StudyTask, TaskMeta
from app.auth import hash_password
from app.automation_engine import AutomationRun
from app.db import Base, get_db
from app.main import app
from app.morning import Morning
from app.notifications import Notification
from app.auth import AuthConfig

ROME = ZoneInfo("Europe/Rome")
FRIDAY = date(2026, 12, 25)
P256 = "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
AUTH = "BTBZMqHH6r4Tts7J_aSIgg"
CRON = {"Authorization": "Bearer segreto-del-cron"}


@pytest.fixture()
def db(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SESSION_SECRET", "x" * 40)
    monkeypatch.setenv("NEXUS_FILES_DIR", str(tmp_path / "files"))
    for name in ("TICKTICK_TOKEN", "NEXUS_AI_BASE_URL", "NEXUS_AI_MODEL", "NEXUS_AI_TOKEN", "NEXUS_STORAGE_URL", "VERCEL", "SETUP_CODE"):
        monkeypatch.delenv(name, raising=False)
    engine = create_engine("sqlite:///" + str(tmp_path / "life.sqlite"), connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    inbox.init_local_schema(engine)
    planner.init_local_schema(engine)

    def connection():
        with Session(engine, expire_on_commit=False, autoflush=False) as session:
            yield session

    app.dependency_overrides[get_db] = connection
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.fixture()
def client(db):
    return TestClient(app)


@pytest.fixture()
def cron(client, db, monkeypatch):
    state = {"now": datetime(2026, 12, 25, 7, 2, tzinfo=ROME), "code": 201, "sent": []}
    monkeypatch.setattr(engine_module, "clock", lambda: state["now"].astimezone(timezone.utc))
    monkeypatch.setattr(morning, "now_in", lambda tz: state["now"].astimezone(tz))

    def send(endpoint, p256dh, auth, message, private):
        state["sent"].append(message)
        return state["code"]

    monkeypatch.setattr(webpush, "send", send)
    client.post("/api/morning/token")
    db.execute(update(Morning).values(cron_hash=hashlib.sha256(b"segreto-del-cron").hexdigest()))
    db.commit()
    state["tick"] = lambda: client.post("/api/jobs/tick", headers=CRON)
    return state


def subscribe(client):
    body = {"endpoint": "https://web.push.apple.com/test-device", "keys": {"p256dh": P256, "auth": AUTH}, "label": "iPhone"}
    assert client.post("/api/morning/devices", json=body).status_code < 300


def rule(client, kind, **changes):
    body = {"enabled": True, "at": "07:00", "days": list(range(7)), "lead": 0, "brief": False, **changes}
    response = client.put(f"/api/personal-automations/{kind}", json=body)
    assert response.status_code == 200, response.text


def runs(client):
    return client.get("/api/personal-automations").json()["runs"]


def test_tick_requires_the_cron_token(client, cron):
    assert client.post("/api/jobs/tick").status_code == 401
    assert client.post("/api/jobs/tick", headers={"Authorization": "Bearer altro"}).status_code == 401
    assert cron["tick"]().status_code == 200


def test_morning_goes_out_once_even_with_repeated_ticks_and_the_alarm(client, cron, db):
    subscribe(client)
    assert cron["tick"]().json()["ran"] == {"morning": "sent"}
    count = len(cron["sent"])
    assert count >= 1 and "Buongiorno" in cron["sent"][0]["title"]
    cron["now"] += timedelta(minutes=5)
    assert cron["tick"]().json()["ran"] == {}
    token = client.post("/api/morning/token").json()["token"]
    client.post("/api/morning/alarm", headers={"Authorization": "Bearer " + token})
    assert len(cron["sent"]) == count
    cron["now"] += timedelta(days=1)
    assert cron["tick"]().json()["ran"] == {"morning": "sent"}


def test_morning_respects_timezone_grace_and_weekdays(client, cron):
    subscribe(client)
    cron["now"] = datetime(2026, 12, 25, 6, 55, tzinfo=ROME)
    assert cron["tick"]().json()["ran"] == {}
    cron["now"] = datetime(2026, 12, 25, 10, 5, tzinfo=ROME)
    assert cron["tick"]().json()["ran"] == {}, "oltre tre ore di ritardo non si invia"
    rule(client, "morning", days=[5, 6])
    cron["now"] = datetime(2026, 12, 25, 7, 5, tzinfo=ROME)
    assert cron["tick"]().json()["ran"] == {}


def test_failed_push_is_retried_with_a_limit_and_one_in_app_notice(client, cron, db):
    subscribe(client)
    cron["code"] = 503
    seen = []
    for _ in range(8):
        seen.append(cron["tick"]().json()["ran"].get("morning"))
        cron["now"] += timedelta(minutes=5)
    assert seen[:4] == ["failed"] * 4 and seen[4:] == [None] * 4
    assert len(db.scalars(select(Notification).where(Notification.category == "automation")).all()) == 1
    assert runs(client)[0]["attempts"] == 4


def test_retry_recovers(client, cron):
    subscribe(client)
    cron["code"] = 503
    cron["tick"]()
    cron["code"], cron["now"] = 201, cron["now"] + timedelta(minutes=5)
    assert cron["tick"]().json()["ran"] == {"morning": "sent"}


def test_without_devices_the_run_says_so(client, cron):
    assert cron["tick"]().json()["ran"] == {"morning": "no_device"}


def test_conditional_automations_stay_silent_without_reason(client, cron, db):
    subscribe(client)
    rule(client, "morning", enabled=False)
    for kind in ("habits", "conflicts", "overdue", "evening", "weekly"):
        rule(client, kind)
    rule(client, "deadlines", lead=3)
    assert set(cron["tick"]().json()["ran"].values()) == {"empty"}
    assert cron["sent"] == []


def test_each_automation_reports_real_data(client, cron, db):
    subscribe(client)
    rule(client, "morning", enabled=False)
    for kind in ("habits", "conflicts", "overdue", "evening", "weekly"):
        rule(client, kind)
    rule(client, "deadlines", lead=3)
    rule(client, "events", lead=30)
    db.add_all([StudyTask(title="Bolletta", kind="other", due_date=FRIDAY - timedelta(days=2)),
                StudyTask(title="Relazione", kind="other", due_date=FRIDAY + timedelta(days=2)),
                StudyTask(title="Fatta", kind="other", done=True, completed_at=cron["now"].astimezone(timezone.utc))])
    db.commit()
    client.post("/api/life/habits", json={"name": "Leggere", "days": list(range(7)), "start_date": "2026-12-01"})
    for title, start, end in (("Dentista", "07:20", "08:20"), ("Riunione", "08:00", "09:00")):
        begun = datetime.fromisoformat(f"2026-12-25T{start}").replace(tzinfo=ROME)
        assert client.post("/api/life/events", json={"title": title, "category": "personal", "starts_at": begun.isoformat(),
                                               "ends_at": datetime.fromisoformat(f"2026-12-25T{end}").replace(tzinfo=ROME).isoformat()}).status_code < 300
    ran = cron["tick"]().json()["ran"]
    assert set(ran.values()) == {"sent"}, ran
    text = "\n".join(m["title"] + "\n" + m["body"] for m in cron["sent"])
    for expected in ("Bolletta", "Relazione: scade tra 2 giorni", "Leggere", "Dentista e Riunione", "07:20 · Dentista", "1 attività completata"):
        assert expected in text, expected
    sent = len(cron["sent"])
    cron["now"] += timedelta(minutes=5)
    assert cron["tick"]().json()["ran"] == {} and len(cron["sent"]) == sent


def test_automation_validation(client):
    base = {"enabled": True, "at": "07:00", "days": [0], "lead": 0}
    assert client.put("/api/personal-automations/events", json=base).status_code == 422
    assert client.put("/api/personal-automations/morning", json={**base, "at": "25:00"}).status_code == 422
    assert client.put("/api/personal-automations/altro", json=base).status_code == 422


def test_priorities_explain_themselves_and_grow_with_time(client, db):
    task = StudyTask(title="Tesi", kind="other", due_date=FRIDAY + timedelta(days=6))
    other = StudyTask(title="Invio", kind="other", due_date=FRIDAY + timedelta(days=6))
    db.add_all([task, other])
    db.flush()
    db.add(TaskMeta(task_id=task.id, priority="high", status="todo"))
    db.add(planner.Placement(key=f"school-{other.id}", dependencies=[f"school-{task.id}"], version=1))
    db.commit()
    first = client.get(f"/api/insights/home/{FRIDAY}").json()["focus"]
    assert [row["title"] for row in first] == ["Tesi"], "un'attività bloccata non viene suggerita"
    assert {"priorità alta", "sblocca un’altra attività", "scade tra 6 giorni"} <= set(first[0]["reasons"])
    later = client.get(f"/api/insights/home/{FRIDAY + timedelta(days=5)}").json()["focus"]
    assert later[0]["score"] > first[0]["score"]


def test_trends_never_average_too_few_days(client):
    for n in range(2):
        assert client.patch(f"/api/daily/{FRIDAY - timedelta(days=n)}", json={"sleep_minutes": 400, "sleep_quality": 4, "weight_grams": 70000}).status_code < 300
    body = client.get(f"/api/insights/trends?end={FRIDAY}&days=7").json()
    assert body["current"]["sleep_minutes"] is None and body["previous"]["sleep_minutes"] is None
    client.patch(f"/api/daily/{FRIDAY - timedelta(days=2)}", json={"sleep_minutes": 460})
    body = client.get(f"/api/insights/trends?end={FRIDAY}&days=7").json()
    assert body["current"]["sleep_minutes"] == 420
    assert body["series"][0]["sleep_minutes"] is None and body["series"][0]["water"] is None


def test_completion_time_follows_the_checkbox(client, db):
    created = client.post("/api/academic/tasks", json={"title": "Spesa", "kind": "other"}).json()
    client.post(f"/api/academic/tasks/{created['id']}/toggle")
    db.expire_all()
    assert db.get(StudyTask, created["id"]).completed_at is not None
    client.post(f"/api/academic/tasks/{created['id']}/toggle")
    db.expire_all()
    assert db.get(StudyTask, created["id"]).completed_at is None


def test_health_import_never_overwrites_manual_values(client, cron):
    token = client.post("/api/morning/token").json()["token"]
    headers = {"Authorization": "Bearer " + token}
    assert client.post("/api/morning/health", json={"steps": 10}).status_code == 401
    client.patch(f"/api/daily/{FRIDAY}", json={"sleep_minutes": 420})
    saved = client.post("/api/morning/health", headers=headers, json={"sleep_minutes": 300, "steps": 5000.4, "weight_kg": 70.25}).json()["saved"]
    assert saved == ["steps", "weight_grams"]
    client.post("/api/morning/health", headers=headers, json={"steps": 6000})
    log = client.get(f"/api/daily/{FRIDAY}").json()["log"]
    assert (log["sleep_minutes"], log["steps"], log["imported"]) == (420, 6000, ["steps", "weight_grams"])
    client.patch(f"/api/daily/{FRIDAY}", json={"steps": 7000})
    client.post("/api/morning/health", headers=headers, json={"steps": 9000})
    assert client.get(f"/api/daily/{FRIDAY}").json()["log"]["steps"] == 7000


def test_health_reads_what_shortcuts_really_sends(client, cron):
    headers = {"Authorization": "Bearer " + client.post("/api/morning/token/health").json()["token"]}
    send = lambda **data: client.post("/api/morning/health", headers=headers, json=data)
    answer = send(steps="8.432", distance_km="5,37 km", flights=["3", 4], heart_rate="70\n80 bpm\n90", heart_min=52.4, heart_max="141")
    assert answer.status_code == 200, answer.text
    assert answer.json()["message"].startswith("Salvati: passi, km, piani di scale, battito medio")
    log = client.get(f"/api/daily/{FRIDAY}").json()["log"]
    assert [log[k] for k in ("steps", "distance_meters", "flights", "heart_rate", "heart_min", "heart_max")] == [8432, 5370, 7, 80, 52, 141]
    row = client.get(f"/api/insights/trends?end={FRIDAY}").json()["series"][-1]
    assert (row["distance_meters"], row["flights"], row["heart_rate"]) == (5370, 7, 80)
    assert client.get("/api/morning").json()["health_at"]


def test_health_ignores_empty_and_unreadable_values(client, cron):
    headers = {"Authorization": "Bearer " + client.post("/api/morning/token/health").json()["token"]}
    send = lambda **data: client.post("/api/morning/health", headers=headers, json=data)
    assert send(steps="", heart_rate=None).status_code == 422
    answer = send(steps=100, heart_rate=900, flights="molti", distance_km="").json()
    assert answer["saved"] == ["steps"] and "Non leggibili: piani di scale, battito medio" in answer["message"]
    assert client.post("/api/morning/health", headers=headers, content='{"steps": NaN}').status_code == 422
    assert send(user_id=2, steps=3).status_code == 422


def test_health_code_is_separate_from_the_alarm(client, cron):
    alarm = {"Authorization": "Bearer " + client.post("/api/morning/token").json()["token"]}
    health = {"Authorization": "Bearer " + client.post("/api/morning/token/health").json()["token"]}
    assert client.post("/api/morning/health", headers=health, json={"steps": 5}).status_code == 200
    assert client.post("/api/morning/health", headers=alarm, json={"steps": 6}).status_code == 200
    assert client.post("/api/morning/alarm", headers=health).status_code == 401
    assert client.post("/api/morning/alarm", headers=alarm).status_code == 200


# --- Documenti ---------------------------------------------------------------

POLICY = "Polizza assicurazione auto. Premio annuo 420 euro, massimale 6 milioni.\nLa copertura scade il 14 marzo 2027 alle ore 24."


def upload(client, name="polizza_auto.txt", mime="text/plain", data=POLICY.encode()):
    started = client.post("/api/documents", json={"filename": name, "mime": mime, "size": len(data)})
    assert started.status_code == 201, started.text
    row = started.json()
    assert client.put(row["upload"], content=data).status_code == 204
    return client.post(f"/api/documents/{row['id']}/complete")


def test_document_life_cycle(client, db, tmp_path):
    row = upload(client).json()
    assert (row["title"], row["category"], row["expires_on"], row["ai"]) == ("polizza auto", "assicurazione", "2027-03-14", False)
    assert client.get("/api/documents").json()["documents"][0]["id"] == row["id"]
    content = client.get(client.get(f"/api/documents/{row['id']}/link").json()["url"])
    assert content.text == POLICY and "sandbox" in content.headers["content-security-policy"]
    found = client.get("/api/documents/search", params={"q": "Quando scade la mia assicurazione?"}).json()
    assert found[0]["document_id"] == row["id"] and "14 marzo 2027" in found[0]["text"]
    assert any(r["group"] == "Documenti" for r in client.get("/api/search?q=massimale").json()["results"])
    edited = client.put(f"/api/documents/{row['id']}", json={"title": "RC Auto", "category": "auto", "tags": ["Auto", "auto"], "expires_on": "2027-01-05"}).json()
    assert edited["tags"] == ["auto"]
    assert any(d["kind"] == "Documento" and d["title"] == "RC Auto" for d in client.get(f"/api/insights/home/{FRIDAY}").json()["deadlines"])
    assert client.delete(f"/api/documents/{row['id']}").status_code == 204
    assert list((tmp_path / "files").iterdir()) == [] and db.scalars(select(documents.Chunk)).all() == []


def test_document_rejects_disguised_and_unsupported_files(client, tmp_path):
    assert client.post("/api/documents", json={"filename": "a.html", "mime": "text/html", "size": 4}).status_code == 415
    assert client.post("/api/documents", json={"filename": "a.pdf", "mime": "application/pdf", "size": 26 * 1024 * 1024}).status_code == 422
    assert upload(client, "finto.pdf", "application/pdf", b"<script>").status_code == 415
    assert client.get("/api/documents").json()["documents"] == [] and list((tmp_path / "files").iterdir()) == []


def test_word_text_and_broken_pdf(client):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Contratto di locazione</w:t></w:r></w:p></w:body></w:document>')
    row = upload(client, "casa.docx", documents.DOCX, buffer.getvalue()).json()
    assert client.get("/api/documents/search?q=locazione").json()[0]["document_id"] == row["id"]
    assert upload(client, "rotto.pdf", "application/pdf", b"%PDF-1.7 rotto").status_code == 200


def test_documents_need_storage_in_the_cloud(client, monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    assert client.get("/api/documents").json()["available"] is False
    assert client.post("/api/documents", json={"filename": "a.txt", "mime": "text/plain", "size": 1}).status_code == 503


# --- Assistente --------------------------------------------------------------

@pytest.fixture()
def model(client, monkeypatch):
    monkeypatch.setenv("NEXUS_AI_BASE_URL", "https://ai.example.test/v1")
    monkeypatch.setenv("NEXUS_AI_MODEL", "prova")
    client.put("/api/assistant/settings", json={"consent": True})
    state = {"script": [], "seen": []}

    def answer(config, messages, tools=None, limit=4000):
        state["seen"].append(json.loads(json.dumps(messages, default=str)))
        step = state["script"].pop(0)
        if isinstance(step, Exception):
            raise step
        if isinstance(step, str):
            return {"role": "assistant", "content": step}
        return {"role": "assistant", "content": None, "tool_calls": [
            {"id": f"c{n}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}} for n, (name, args) in enumerate(step)]}

    monkeypatch.setattr(ai, "chat", answer)
    return state


def ask(client, text, **extra):
    return client.post("/api/assistant/chat", json={"text": text, **extra})


def test_assistant_is_honest_when_not_ready(client):
    assert ask(client, "Ciao").status_code == 403
    client.put("/api/assistant/settings", json={"consent": True})
    assert ask(client, "Ciao").status_code == 503
    assert client.get("/api/assistant").json()["configured"] is False


def test_assistant_creates_on_request_and_keeps_history(client, db, model):
    model["script"] = [[("create_event", {"title": "Dentista", "day": "2026-12-28", "start": "15:00"}),
                        ("create_task", {"title": "Comprare latte", "due_date": "2026-12-26", "subtasks": ["Intero"]})], "Ho aggiunto entrambi."]
    body = ask(client, "Lunedì dentista alle 15 e domani comprare latte").json()
    assert [a["status"] for a in body["message"]["actions"]] == ["done", "done"]
    event = client.get("/api/life/events").json()
    assert any(e["title"] == "Dentista" for e in (event if isinstance(event, list) else event["events"]))
    model["script"] = ["Certo."]
    ask(client, "Grazie", conversation_id=body["conversation_id"])
    assert any("Comprare latte" in str(m["content"]) for m in model["seen"][-1] if m["role"] == "assistant")
    talk = client.get(f"/api/assistant/conversations/{body['conversation_id']}").json()
    assert [m["role"] for m in talk["messages"]] == ["user", "assistant"] * 2
    assert client.delete(f"/api/assistant/conversations/{body['conversation_id']}").status_code == 204


def test_destructive_actions_wait_for_confirmation(client, db, model):
    db.add_all([StudyTask(title="Vecchia", kind="other"), StudyTask(title="Da tenere", kind="other")])
    db.commit()
    first, second = db.scalars(select(StudyTask.id).order_by(StudyTask.id)).all()
    model["script"] = [[("delete_task", {"id": first}), ("delete_task", {"id": second})], "Confermi?"]
    message = ask(client, "Elimina la vecchia").json()["message"]
    assert message["actions"][0]["label"] == "Eliminare l’attività «Vecchia»" and message["actions"][0]["status"] == "pending"
    assert len(db.scalars(select(StudyTask.id)).all()) == 2
    url = f"/api/assistant/messages/{message['id']}/actions/"
    assert client.post(url + "0", json={"approve": True}).json()["actions"][0]["status"] == "done"
    assert client.post(url + "1", json={"approve": False}).json()["actions"][1]["status"] == "rejected"
    assert client.post(url + "0", json={"approve": True}).status_code == 409
    db.expire_all()
    assert db.scalars(select(StudyTask.title)).all() == ["Da tenere"]


def test_document_answer_cites_only_documents_really_read(client, model):
    model["script"] = [json.dumps({"title": "polizza auto", "category": "assicurazione", "expires_on": "2027-03-14", "summary": "RC auto."})]
    uploaded = upload(client).json()
    assert uploaded["ai"] is True and uploaded["summary"] == "RC auto."
    document = uploaded["id"]
    model["script"] = [[("search_documents", {"query": "scadenza assicurazione"})], f"Scade il 14 marzo 2027 [doc:{document}]. Vedi anche [doc:999]."]
    message = ask(client, "Quando scade la mia assicurazione?").json()["message"]
    assert "[doc" not in message["content"]
    assert [s["title"] for s in message["sources"]] == ["polizza auto"]


def test_bad_tool_calls_do_not_break_the_chat(client, model):
    model["script"] = [[("create_event", {"title": "x"}), ("inventato", {}), ("delete_task", {"id": 999})], "Mi serve l’orario."]
    message = ask(client, "Aggiungi x").json()["message"]
    assert message["actions"] == [] and message["content"] == "Mi serve l’orario."
    assert sum(m["role"] == "tool" and "errore" in m["content"] for m in model["seen"][-1]) == 3


def test_failure_after_an_action_still_reports_it(client, model):
    from fastapi import HTTPException
    model["script"] = [[("remember", {"fact": "Preferisce allenarsi la mattina"})], HTTPException(502, "giù")]
    message = ask(client, "Ricorda che mi alleno di mattina").json()["message"]
    assert message["actions"][0]["status"] == "done"
    memory = client.get("/api/assistant").json()["memory"]
    assert memory[0]["fact"] == "Preferisce allenarsi la mattina"
    assert client.delete(f"/api/assistant/memory/{memory[0]['id']}").status_code == 204


def test_own_key_is_sealed_never_returned_and_never_moves_provider(client, db):
    save = lambda **body: client.put("/api/assistant/settings", json={"consent": True, **body}).status_code
    assert save(provider="openrouter", token="sk-prova-segreta") == 204
    assert "sk-prova" not in client.get("/api/assistant").text and client.get("/api/assistant").json()["own_key"] is True
    assert "sk-prova" not in db.get(ai.AiSettings, 1).token
    assert save(provider="openrouter", model="anthropic/claude-sonnet-5.6") == 204
    assert client.get("/api/assistant").json()["own_key"] is True
    assert save(provider="gateway") == 204
    assert client.get("/api/assistant").json()["own_key"] is False


# --- Accesso -----------------------------------------------------------------

def test_password_change_and_one_time_recovery(client, db):
    db.add(AuthConfig(id=1, password_hash=hash_password("vecchia-password")))
    db.commit()
    assert client.post("/api/auth/password", json={"current": "sbagliata", "password": "nuova-password"}).status_code == 401
    assert client.post("/api/auth/password", json={"current": "vecchia-password", "password": "nuova-password"}).status_code == 200
    code = client.post("/api/auth/recovery-code", json={"current": "nuova-password"}).json()["code"]
    assert client.post("/api/auth/recover", json={"code": code, "password": "terza-password"}).status_code == 200
    assert client.post("/api/auth/recover", json={"code": code, "password": "quarta-password"}).status_code == 401
    assert client.post("/api/auth/login", json={"password": "terza-password"}).status_code == 200


def test_recovery_guesses_are_locked(client, db):
    db.add(AuthConfig(id=1, password_hash=hash_password("vecchia-password")))
    db.commit()
    codes = [client.post("/api/auth/recover", json={"code": "x" * 20, "password": "nuova-password"}).status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]


def test_goal_progress_history(client):
    goal = client.post("/api/life/goals", json={"title": "Libri", "goal_type": "numeric", "target_value": 10, "current_value": 3}).json()
    assert client.get(f"/api/life/goals/{goal['id']}/progress").json()[-1]["progress"] == 30
