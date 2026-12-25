from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import braindump, inbox, morning, planner, ticktick, webpush
from app.auth import require_auth
from app.db import Base, get_db
from app.main import app

FRIDAY = date(2026, 12, 25)
P256 = "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
AUTH = "BTBZMqHH6r4Tts7J_aSIgg"
APPLE = "https://web.push.apple.com/test-device"


@pytest.fixture()
def client(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SESSION_SECRET", "x" * 40)
    monkeypatch.delenv("TICKTICK_TOKEN", raising=False)
    engine = create_engine("sqlite:///" + str(tmp_path / "daily.sqlite"), connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    inbox.init_local_schema(engine)
    planner.init_local_schema(engine)

    def connection():
        with Session(engine, expire_on_commit=False, autoflush=False) as session:
            yield session

    app.dependency_overrides[get_db] = connection
    yield TestClient(app)
    engine.dispose()


@pytest.fixture()
def wake(client, monkeypatch):
    clock = {"now": datetime(2026, 12, 25, 7, 10, tzinfo=ZoneInfo("Europe/Rome"))}
    sent = []
    status = {"code": 201}
    monkeypatch.setattr(morning, "now_in", lambda tz: clock["now"].astimezone(tz))

    def send(endpoint, p256dh, auth, message, private):
        sent.append((endpoint, message))
        return status["code"]

    monkeypatch.setattr(webpush, "send", send)
    token = client.post("/api/morning/token").json()["token"]
    return clock, sent, status, {"Authorization": "Bearer " + token}


def test_encryption_matches_rfc_8291_vector():
    key = webpush.load_private_key("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw")
    body = webpush.encrypt(b"When I grow up, I want to be a watermelon", P256, AUTH, key=key,
                           salt=webpush.unb64("DGv6ra1nlYgDCS1FRnbzlw"))
    assert webpush.b64(body) == ("DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6Tlz"
                                 "AC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")


def test_vapid_signature_is_verifiable():
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, utils
    private = webpush.new_private_key()
    token = webpush.authorization(APPLE, private).split("t=")[1].split(",")[0]
    head, _, signature = token.rpartition(".")
    raw = webpush.unb64(signature)
    der = utils.encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    webpush.load_private_key(private).public_key().verify(der, head.encode(), ec.ECDSA(hashes.SHA256()))
    import json
    claims = json.loads(webpush.unb64(head.split(".")[1]))
    assert claims["aud"] == "https://web.push.apple.com" and claims["sub"].startswith("https://")


@pytest.mark.parametrize("url,ok", [
    (APPLE, True), ("https://fcm.googleapis.com/fcm/send/x", True), ("http://web.push.apple.com/x", False),
    ("https://web.push.apple.com.evil.test/x", False), ("https://127.0.0.1/x", False),
    ("https://user@web.push.apple.com/x", False), ("https://evilpush.apple.com/x", False), ("https://web.push.apple.com:99999/x", False)])
def test_push_endpoint_allowlist(url, ok):
    assert webpush.allowed_endpoint(url) is ok


@pytest.mark.parametrize("line,expected", [
    ("dentista mar 16:00", {"kind": "event", "title": "Dentista", "day": date(2026, 12, 29), "time": "16:00"}),
    ("palestra ogni lun, mer e ven alle 7", {"kind": "habit", "title": "Palestra", "days": [0, 2, 4], "time": "07:00"}),
    ("camminare ogni giorno alle 18", {"kind": "habit", "title": "Camminare", "days": list(range(7)), "time": "18:00"}),
    ("- comprare i fiori", {"kind": "task", "title": "Comprare i fiori", "day": None}),
    ("consegnare la relazione entro venerdì", {"kind": "task", "title": "Consegnare la relazione", "day": FRIDAY}),
    ("volo il 3 gennaio alle 9.40", {"kind": "event", "title": "Volo", "day": date(2027, 1, 3), "time": "09:40"}),
    ("ripasso domani dalle 15 alle 16:30", {"kind": "event", "title": "Ripasso", "day": date(2026, 12, 26), "time": "15:00", "end": "16:30"}),
    ("pagare bollo 31/12", {"kind": "task", "title": "Pagare bollo", "day": date(2026, 12, 31)}),
    ("comprare 6 uova", {"kind": "task", "title": "Comprare 6 uova", "day": None}),
    ("chiamare Marta per il mercato", {"kind": "task", "title": "Chiamare Marta per il mercato", "day": None}),
])
def test_brain_dump_reads_italian(line, expected):
    row = braindump.parse_line(line, FRIDAY)
    assert {key: row[key] for key in expected} == expected


def test_day_log_updates_only_sent_fields(client):
    assert client.patch(f"/api/daily/{FRIDAY}", json={"water": 3}).json()["water"] == 3
    row = client.patch(f"/api/daily/{FRIDAY}", json={"mood": 4, "line": " Bella giornata "}).json()
    assert (row["water"], row["mood"], row["line"]) == (3, 4, "Bella giornata")
    assert client.patch(f"/api/daily/{FRIDAY}", json={"mood": None}).json()["mood"] is None
    assert client.patch(f"/api/daily/{FRIDAY}", json={}).status_code == 422
    assert client.patch(f"/api/daily/{FRIDAY}", json={"water": 31}).status_code == 422
    page = client.get(f"/api/daily/{FRIDAY + timedelta(days=1)}").json()
    assert page["log"]["water"] == 0 and page["week"][5]["water"] == 3 and page["lines"][0]["line"] == "Bella giornata"
    assert client.put("/api/daily/year/2026", json={"word": "Costanza", "scores": {"soldi": 3}}).status_code == 204
    assert client.put("/api/daily/year/2026", json={"scores": {"altro": 3}}).status_code == 422
    year = client.get("/api/daily/year/2026").json()
    assert year["word"] == "Costanza" and year["scores"]["soldi"] == 3 and year["scores"]["mente"] == 5
    assert [row["day"] for row in year["days"]] == [str(FRIDAY)]


def save(client, text, day=FRIDAY):
    items = client.post("/api/daily/sort", json={"text": text, "day": str(day)}).json()
    return client.post("/api/daily/sort/save", json={"items": items, "zone": "Europe/Rome", "today": str(day)})


def test_sorted_thoughts_become_the_agenda(client):
    assert save(client, "dentista oggi 16:00\nmeditare ogni giorno alle 8\ncomprare fiori\nchiamare la banca oggi").status_code == 201
    page = client.get(f"/api/daily/{FRIDAY}").json()
    assert [(item["kind"], item["title"], item["time"]) for item in page["items"]] == [
        ("event", "Dentista", "16:00"), ("task", "Chiamare la banca", None)]
    assert page["habits"][0]["time"] == "08:00" and page["habits"][0]["streak"] == 0
    assert [row["title"] for row in page["list"]] == ["Comprare fiori"]
    late = client.get(f"/api/daily/{FRIDAY + timedelta(days=1)}").json()["items"]
    assert [(item["title"], item["late"]) for item in late] == [("Chiamare la banca", True)]
    habit = page["habits"][0]["id"]
    client.post(f"/api/life/habits/{habit}/log?day={FRIDAY}", json={"value": 1, "completed": True})
    assert client.get(f"/api/daily/{FRIDAY}").json()["habits"][0]["streak"] == 1
    assert client.post("/api/daily/sort/save", json={"today": str(FRIDAY), "items": [{"kind": "event", "title": "x"}]}).status_code == 422


def test_agenda_uses_the_personal_time_zone(client):
    client.post("/api/life/events", json={"title": "Brindisi", "starts_at": "2026-12-24T23:30:00Z"})
    assert client.get(f"/api/daily/{FRIDAY}").json()["items"][0]["time"] == "00:30"
    assert client.get("/api/daily/2026-12-24").json()["items"] == []
    assert client.get("/api/daily/2026-12-24?zone=Nessuno/Qui").status_code == 422


def test_alarm_sends_the_day_once(client, wake):
    clock, sent, _, header = wake
    assert client.post("/api/morning/devices", json={"endpoint": APPLE, "keys": {"p256dh": P256, "auth": AUTH}, "name": "iPhone"}).status_code == 201
    assert client.post("/api/morning/devices", json={"endpoint": APPLE, "keys": {"p256dh": P256, "auth": AUTH}, "name": "iPhone"}).status_code == 201
    assert len(client.get("/api/morning").json()["devices"]) == 1
    save(client, "dentista oggi 16:00\nmeditare ogni giorno\npagare affitto oggi")
    first = client.post("/api/morning/alarm", headers=header).json()
    assert first["status"] == "sent" and first["title"] == "Buongiorno! Venerdì 25: 2 cose da fare e 1 abitudine"
    assert first["body"].splitlines() == ["16:00 Dentista", "✅ Pagare affitto", "🔁 Meditare"]
    assert [message["title"] for _, message in sent] == [first["title"], "16:00 · Dentista", "✅ Pagare affitto"]
    assert client.post("/api/morning/alarm", headers=header).json()["status"] == "already_sent"
    assert len(sent) == 3
    assert client.get("/api/notifications").json()[0]["title"] == first["title"]
    clock["now"] += timedelta(days=1)
    assert client.post("/api/morning/alarm", headers=header).json()["status"] == "sent"


def test_alarm_rejects_bad_tokens_naps_and_disabled(client, wake):
    clock, sent, _, header = wake
    assert client.post("/api/morning/alarm").status_code == 401
    assert client.post("/api/morning/alarm", headers={"Authorization": "Bearer sbagliato"}).status_code == 401
    clock["now"] = clock["now"].replace(hour=15)
    assert client.post("/api/morning/alarm", headers=header).json()["status"] == "outside_morning"
    clock["now"] = clock["now"].replace(hour=8)
    settings = {"enabled": False, "each": False, "timezone": "Europe/Rome"}
    assert client.put("/api/morning", json=settings).status_code == 204
    assert client.post("/api/morning/alarm", headers=header).json()["status"] == "disabled"
    client.put("/api/morning", json={**settings, "enabled": True})
    assert client.post("/api/morning/alarm", headers=header).json()["status"] == "no_device"
    assert sent == []
    client.post("/api/morning/token")
    assert client.post("/api/morning/alarm", headers=header).status_code == 401


def test_alarm_needs_no_session_but_settings_do(client, wake):
    app.dependency_overrides.pop(require_auth)
    assert client.get("/api/morning").status_code == 401
    assert client.get(f"/api/daily/{FRIDAY}").status_code == 401
    assert client.post("/api/morning/token").status_code == 401
    assert client.post("/api/morning/alarm", headers=wake[3]).status_code == 200


def test_revoked_devices_are_removed_and_key_is_stable(client, wake):
    _, _, status, _ = wake
    status["code"] = 410
    client.post("/api/morning/devices", json={"endpoint": APPLE, "keys": {"p256dh": P256, "auth": AUTH}})
    before = client.get("/api/morning").json()
    assert client.post("/api/morning/test").json()["sent"] == 0
    after = client.get("/api/morning").json()
    assert after["devices"] == [] and after["public_key"] == before["public_key"] and after["last_day"] is None
    bad = {"endpoint": "https://example.com/x", "keys": {"p256dh": P256, "auth": AUTH}}
    assert client.post("/api/morning/devices", json=bad).status_code == 422
    assert client.post("/api/morning/devices", json={"endpoint": APPLE, "keys": {"p256dh": "AAAA", "auth": AUTH}}).status_code == 422


def test_failed_briefing_can_be_retried(client, wake, monkeypatch):
    header = wake[3]
    original = morning.compose
    monkeypatch.setattr(morning, "compose", lambda *_: (_ for _ in ()).throw(RuntimeError("guasto")))
    with pytest.raises(RuntimeError):
        client.post("/api/morning/alarm", headers=header)
    monkeypatch.setattr(morning, "compose", original)
    assert client.post("/api/morning/alarm", headers=header).json()["status"] == "no_device"


def test_ticktick_tasks_join_the_briefing(client, wake, monkeypatch):
    row = {"id": "a", "project_id": "casa", "title": "Spesa", "due_date": "2026-12-25", "overdue": False, "project_name": "Casa"}
    monkeypatch.setattr(ticktick, "list_tasks", lambda db: {"tasks": [row, {**row, "id": "b", "title": "Poi", "due_date": "2026-12-28"}]})
    assert client.post("/api/morning/alarm", headers=wake[3]).json()["body"] == "✅ Spesa"
