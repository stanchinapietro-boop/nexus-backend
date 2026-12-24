import imaplib
import socket

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import integrations as ig
from app import main, ticktick, vault
from app.auth import require_auth
from app.db import get_db

SECRET = "token-segretissimo"


@pytest.fixture
def ctx(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET", "s" * 40)
    for name in ("TICKTICK_TOKEN", "NEXUS_PREVIEW_TICKTICK_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    ticktick.IntegrationToken.__table__.create(engine)
    with Session(engine) as db:
        main.app.dependency_overrides[get_db] = lambda: db
        yield TestClient(main.app), db


def answer(monkeypatch, status, body):
    seen = []

    def fake(method, url, **kw):
        seen.append((method, url, kw))
        return httpx.Response(status, json=body, request=httpx.Request(method, url))
    monkeypatch.setattr(httpx, "request", fake)
    return seen


def test_login_required(ctx):
    main.app.dependency_overrides.pop(require_auth)
    from app.auth import AuthConfig
    AuthConfig.__table__.create(ctx[1].get_bind())
    assert ctx[0].get("/api/integrations").status_code == 401
    assert ctx[0].put("/api/integrations/todoist", json={"fields": {"token": "x"}}).status_code == 401


def test_connect_encrypts_reads_and_disconnects(ctx, monkeypatch):
    client, db = ctx
    seen = answer(monkeypatch, 200, {"results": [
        {"id": "2", "content": "Dopo", "due": None},
        {"id": "1", "content": "Prima", "due": {"date": "2026-12-30"}}], "next_cursor": None})
    r = client.put("/api/integrations/todoist", json={"fields": {"token": SECRET}})
    assert r.status_code == 200 and r.json()["found"] == 2
    assert seen[0][2]["headers"]["Authorization"] == f"Bearer {SECRET}"
    stored = db.get(ticktick.IntegrationToken, "app:todoist").access_token
    assert SECRET not in stored and SECRET in vault.unseal(stored)
    listing = client.get("/api/integrations")
    assert SECRET not in listing.text and "reader" not in listing.json()[0]
    assert [s["id"] for s in listing.json() if s["connected"]] == ["todoist"]
    rows = client.get("/api/integrations/todoist/items").json()
    assert [i["title"] for i in rows] == ["Prima", "Dopo"]
    assert rows == client.get("/api/integrations/todoist/items").json()
    assert client.delete("/api/integrations/todoist").status_code == 204
    assert client.get("/api/integrations/todoist/items").status_code == 404


def test_rejected_credentials_are_not_saved_and_do_not_log_out(ctx, monkeypatch):
    client, db = ctx
    answer(monkeypatch, 401, {})
    for sid, fields in {"todoist": {"token": "x"}, "notion": {"token": "x"}, "github": {"token": "x"},
                        "ticktick": {"token": "x"}, "trello": {"key": "k", "token": "x"}}.items():
        r = client.put(f"/api/integrations/{sid}", json={"fields": fields})
        assert r.status_code == 424, sid  # mai 401: il frontend chiuderebbe la sessione
    assert db.query(ticktick.IntegrationToken).count() == 0


@pytest.mark.parametrize("sid,fields", [
    ("todoist", {}), ("todoist", {"token": "a\r\nX: y"}), ("trello", {"key": 'a"', "token": "b"}),
    ("gmail", {"email": "a@b.it x", "password": "p"}), ("gmail", {"email": "nome", "password": "p"})])
def test_bad_fields(ctx, sid, fields):
    assert ctx[0].put(f"/api/integrations/{sid}", json={"fields": fields}).status_code == 400


def test_unknown_service(ctx):
    assert ctx[0].put("/api/integrations/boh", json={"fields": {}}).status_code == 404


def test_ticktick_token_is_shared_with_tasks(ctx, monkeypatch):
    client, db = ctx
    answer(monkeypatch, 200, [{"id": "p", "name": "Scuola"}])
    assert client.put("/api/integrations/ticktick", json={"fields": {"token": SECRET}}).status_code == 200
    assert SECRET not in db.get(ticktick.IntegrationToken, "ticktick").access_token
    assert ticktick._token(db) == SECRET
    assert client.get("/api/ticktick/status").json()["connected"] is True


def test_changed_secret_asks_to_reconnect(ctx, monkeypatch):
    sealed = vault.seal("x")
    monkeypatch.setenv("SESSION_SECRET", "z" * 40)
    with pytest.raises(HTTPException) as e:
        vault.unseal(sealed)
    assert e.value.status_code == 424


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "::ffff:127.0.0.1", "100.64.0.1"])
def test_private_addresses_blocked(monkeypatch, ip):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", ("8.8.8.8", 443)), (0, 0, 0, "", (ip, 443))])
    with pytest.raises(HTTPException) as e:
        ig.download("https://calendario.example/x.ics")
    assert e.value.status_code == 400


@pytest.mark.parametrize("url", ["http://example.com/a", "file:///etc/passwd", "https://u:p@example.com", "https://example.com:22/", "https://example.com:x/", "ciao"])
def test_unsafe_urls_blocked(url):
    with pytest.raises(HTTPException) as e:
        ig.download(url)
    assert e.value.status_code == 400


def test_calendar_expands_recurrences(monkeypatch):
    from datetime import datetime, timedelta, timezone
    start = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y%m%dT100000Z")
    ics = f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\nBEGIN:VEVENT\r\nUID:a\r\nDTSTAMP:{start}\r\nDTSTART:{start}\r\nRRULE:FREQ=WEEKLY;COUNT=3\r\nSUMMARY:Allenamento\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    monkeypatch.setattr(ig, "download", lambda url: ics.encode())
    rows = ig.read_ics({"url": "x"})
    assert [r["title"] for r in rows] == ["Allenamento"] * 3 and len({r["key"] for r in rows}) == 3
    monkeypatch.setattr(ig, "download", lambda url: b"<html>")
    with pytest.raises(HTTPException) as e:
        ig.read_ics({"url": "x"})
    assert e.value.status_code == 400


def test_feed_drops_script_links_and_entities(ctx, monkeypatch):
    monkeypatch.setattr(ig, "download", lambda url: b"<rss><channel><item><title>A</title><link>javascript:alert(1)</link></item><item><title>B</title><link>https://b.it</link><pubDate>Thu, 24 Dec 2026 10:00:00 GMT</pubDate></item></channel></rss>")
    rows = ig.read_rss({"url": "x"})
    assert [r["url"] for r in rows] == ["", "https://b.it"] and rows[1]["when"].startswith("2026-12-24")
    monkeypatch.setattr(ig, "download", lambda url: b'<!DOCTYPE x [<!ENTITY a "b">]><rss>&a;</rss>')
    with pytest.raises(HTTPException) as e:
        ig.read_rss({"url": "x"})
    assert e.value.status_code == 400


class Box:
    def __init__(self, host, timeout):
        self.calls = []
        Box.last = self

    def login(self, user, password):
        if password != "abcdabcdabcdabcd":
            raise imaplib.IMAP4.error("no")

    def select(self, name, readonly=False):
        assert readonly

    def uid(self, command, *args):
        if command == "SEARCH":
            return "OK", [b"3 4"]
        assert "PEEK" in args[1]
        return "OK", [(b"3", b"Subject: =?utf-8?q?Perch=C3=A9?=\r\nFrom: Anna <a@b.it>\r\nDate: Thu, 24 Dec 2026 10:00:00 +0100\r\nMessage-ID: <x@y>\r\n\r\n"), b")"]

    def logout(self):
        pass


def test_gmail_reads_headers_without_marking_read(ctx, monkeypatch):
    monkeypatch.setattr(imaplib, "IMAP4_SSL", Box)
    fields = {"email": "io@gmail.com", "password": "abcd abcd abcd abcd"}
    assert ctx[0].put("/api/integrations/gmail", json={"fields": fields}).json() == {"ok": True, "found": 1}
    row = ctx[0].get("/api/integrations/gmail/items").json()[0]
    assert row["title"] == "Perché" and row["when"].startswith("2026-12-24T09:00") and "rfc822msgid%3Ax%40y" in row["url"]
    assert ctx[0].put("/api/integrations/gmail", json={"fields": {**fields, "password": "sbagliata"}}).status_code == 424
