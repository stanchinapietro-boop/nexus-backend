"""Collegamenti personali in sola lettura. Le credenziali entrano, vengono verificate e non escono più."""
import email
import email.policy
import email.utils
import hashlib
import imaplib
import ipaddress
import json
import re
import socket
import uuid
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote, urljoin, urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import ticktick
from .db import get_db
from .ticktick import IntegrationToken
from .vault import seal, unseal

router = APIRouter(prefix="/api/integrations", tags=["integrations"])
LIMIT = 30
MAX_BYTES = 5_000_000


class Rejected(Exception):
    """Credenziali o permessi rifiutati dal servizio."""


def item(key, title, detail="", when=None, url=""):
    if isinstance(when, datetime):
        when = when.astimezone(timezone.utc).isoformat()
    elif isinstance(when, date):
        when = when.isoformat()
    # I collegamenti arrivano da fuori: ammessi solo indirizzi web.
    safe = url if urlsplit(url or "").scheme in ("http", "https") else ""
    return {"key": str(key), "title": (title or "Senza titolo").strip()[:200] or "Senza titolo",
            "detail": (detail or "").strip()[:300], "when": when, "url": safe}


# --- Rete -------------------------------------------------------------------

def _public_ip(host: str) -> str:
    try:
        found = {row[4][0] for row in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
    except (OSError, UnicodeError):
        raise HTTPException(400, "Indirizzo non raggiungibile.")
    if not found or not all(ipaddress.ip_address(ip).is_global for ip in found):
        raise HTTPException(400, "Sono ammessi solo indirizzi pubblici.")
    return sorted(found, key=lambda ip: ":" in ip)[0]


def download(url: str) -> bytes:
    """Scarica un indirizzo scelto dall'utente senza poter raggiungere reti interne, nemmeno con redirect."""
    url = re.sub(r"^webcal://", "https://", url.strip(), flags=re.I)
    for _ in range(4):
        parts = urlsplit(url)
        try:
            port = parts.port
        except ValueError:
            port = -1
        if parts.scheme != "https" or not parts.hostname or parts.username or port not in (None, 443):
            raise HTTPException(400, "Serve un indirizzo completo che inizi con https://")
        host = parts.hostname
        ip = _public_ip(host)
        target = httpx.URL(url).copy_with(host=ip)  # stesso IP appena controllato
        with httpx.Client(timeout=20, trust_env=False) as client:
            with client.stream("GET", target, headers={"Host": host, "User-Agent": "NEXUS"},
                               extensions={"sni_hostname": host}) as r:
                if r.is_redirect:
                    url = urljoin(url, r.headers.get("location", ""))
                    continue
                if r.status_code in (401, 403, 404, 410):
                    raise Rejected()
                if r.status_code >= 400:
                    raise HTTPException(502, f"Il servizio ha risposto {r.status_code}.")
                body = bytearray()
                for chunk in r.iter_bytes():
                    body += chunk
                    if len(body) > MAX_BYTES:
                        raise HTTPException(400, "Il contenuto supera 5 MB.")
                return bytes(body)
    raise HTTPException(400, "Troppi reindirizzamenti.")


def call(method, url, headers, **kw):
    r = httpx.request(method, url, headers=headers, timeout=20, **kw)
    if r.status_code in (400, 401, 403):
        raise Rejected()
    if r.status_code >= 400:
        raise HTTPException(502, f"Il servizio ha risposto {r.status_code}.")
    return r.json()


# --- Lettori: ricevono i campi salvati, restituiscono gli elementi -----------

def imap_reader(host, link):
    def read(f):
        try:
            box = imaplib.IMAP4_SSL(host, timeout=20)
        except OSError:
            raise HTTPException(502, "Server di posta non raggiungibile.")
        try:
            try:
                box.login(f["email"], re.sub(r"\s", "", f["password"]))
            except imaplib.IMAP4.error:
                raise Rejected()
            box.select("INBOX", readonly=True)  # non segna nulla come letto
            _, found = box.uid("SEARCH", "UNSEEN")
            ids = (found[0] or b"").split()[-LIMIT:]
            if not ids:
                return []
            _, rows = box.uid("FETCH", b",".join(ids).decode(),
                              "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)])")
            out = []
            for row in rows:
                if not isinstance(row, tuple):
                    continue
                msg = email.message_from_bytes(row[1], policy=email.policy.default)
                mid = str(msg["message-id"] or "").strip()
                try:
                    when = email.utils.parsedate_to_datetime(str(msg["date"]))
                    when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
                except (TypeError, ValueError):
                    when = None
                out.append(item(mid or hashlib.sha256(row[1]).hexdigest(), str(msg["subject"] or "(senza oggetto)"),
                                str(msg["from"] or ""), when, link(mid)))
            return sorted(out, key=lambda i: i["when"] or "", reverse=True)
        except (imaplib.IMAP4.error, OSError):
            raise HTTPException(502, "Lettura della posta interrotta. Riprova.")
        finally:
            try:
                box.logout()
            except (imaplib.IMAP4.error, OSError):
                pass
    return read


def read_ics(f):
    import icalendar
    import recurring_ical_events
    data = download(f["url"])
    now = datetime.now(timezone.utc)
    try:
        events = recurring_ical_events.of(icalendar.Calendar.from_ical(data)).between(now, now + timedelta(days=30))
        rows = []
        for e in events:
            start = e["DTSTART"].dt
            if isinstance(start, datetime) and start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            rows.append(item(f"{e.get('UID', '')}|{start.isoformat()}", str(e.get("SUMMARY", "")),
                             str(e.get("LOCATION", "")), start, str(e.get("URL", ""))))
    except Exception:
        raise HTTPException(400, "L’indirizzo non contiene un calendario iCal leggibile.")
    return sorted(rows, key=lambda i: i["when"])[:LIMIT]


def read_rss(f):
    from defusedxml import ElementTree
    try:
        root = ElementTree.fromstring(download(f["url"]))
    except (ElementTree.ParseError, ValueError):
        raise HTTPException(400, "L’indirizzo non contiene un feed RSS o Atom leggibile.")
    out = []
    for node in root.iter():
        if node.tag.rsplit("}", 1)[-1] not in ("item", "entry"):
            continue
        got = {}
        for child in node:
            name = child.tag.rsplit("}", 1)[-1]
            if name == "link" and child.get("rel", "alternate") != "alternate":
                continue
            got.setdefault(name, (child.get("href") if name == "link" else None) or "".join(child.itertext()).strip())
        stamp, when = got.get("pubDate") or got.get("published") or got.get("updated") or got.get("date") or "", None
        for parse in (email.utils.parsedate_to_datetime, datetime.fromisoformat):
            try:
                when = parse(stamp)
                when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
                break
            except (TypeError, ValueError):
                continue
        out.append(item(got.get("guid") or got.get("id") or got.get("link") or got.get("title"),
                        got.get("title"), "", when, got.get("link", "")))
        if len(out) == LIMIT:
            break
    if not out and root.tag.rsplit("}", 1)[-1] not in ("rss", "feed", "RDF"):
        raise HTTPException(400, "L’indirizzo non contiene un feed RSS o Atom leggibile.")
    return out


def by_due(rows):
    return sorted(rows, key=lambda i: i["when"] or "9999")[:LIMIT]


def read_todoist(f):
    rows, cursor = [], None
    for _ in range(5):
        page = call("GET", "https://api.todoist.com/api/v1/tasks", {"Authorization": f"Bearer {f['token']}"},
                    params={"limit": 200, **({"cursor": cursor} if cursor else {})})
        rows += page["results"]
        cursor = page.get("next_cursor")
        if not cursor:
            break
    return by_due([item(t["id"], t["content"], t.get("description"), (t.get("due") or {}).get("date"),
                        f"https://app.todoist.com/app/task/{t['id']}") for t in rows])


def read_trello(f):
    auth = f'OAuth oauth_consumer_key="{f["key"]}", oauth_token="{f["token"]}"'
    cards = call("GET", "https://api.trello.com/1/members/me/cards", {"Authorization": auth},
                 params={"filter": "visible", "fields": "name,due,dueComplete,url"})
    return by_due([item(c["id"], c["name"], "", c.get("due"), c.get("url", "")) for c in cards if not c.get("dueComplete")])


def read_notion(f):
    data = call("POST", "https://api.notion.com/v1/search",
                {"Authorization": f"Bearer {f['token']}", "Notion-Version": "2025-09-03"},
                json={"page_size": LIMIT, "sort": {"direction": "descending", "timestamp": "last_edited_time"}})
    out = []
    for p in data["results"]:
        title = p.get("title") or next((v.get("title") for v in (p.get("properties") or {}).values()
                                        if isinstance(v, dict) and v.get("type") == "title"), None) or []
        out.append(item(p["id"], "".join(t.get("plain_text", "") for t in title),
                        "Pagina" if p.get("object") == "page" else "Database", p.get("last_edited_time"), p.get("url") or ""))
    return out


def read_github(f):
    rows = call("GET", "https://api.github.com/issues",
                {"Authorization": f"Bearer {f['token']}", "Accept": "application/vnd.github+json"},
                params={"filter": "all", "state": "open", "sort": "updated", "per_page": LIMIT})
    return [item(i["id"], i["title"], (i.get("repository") or {}).get("full_name", ""), i.get("updated_at"),
                 i.get("html_url", "")) for i in rows]


def read_ticktick(f):
    rows = []
    for p in ticktick._req(f["token"], "GET", "/project")[:10]:
        rows.append(item(p["id"], p.get("name", ""), "Lista"))
    return rows


# --- Catalogo ----------------------------------------------------------------

def field(name, label, secret=True, kind="text"):
    return {"name": name, "label": label, "secret": secret, "kind": kind}


def service(name, group, shows, reader, fields, steps, link, inbox="other"):
    return {"name": name, "group": group, "shows": shows, "reader": reader, "fields": fields,
            "steps": steps, "link": link, "inbox": inbox}


MAIL = [field("email", "Indirizzo email", False, "email"), field("password", "Password per le app")]
ICS = [field("url", "Indirizzo del calendario (iCal)")]
TOKEN = [field("token", "Token")]
SOON = "Eventi dei prossimi 30 giorni"
SERVICES = {
    "gmail": service("Gmail", "Posta", "Email non lette", imap_reader(
        "imap.gmail.com", lambda mid: "https://mail.google.com/mail/u/0/#search/" + quote("rfc822msgid:" + mid.strip("<>"), safe="") if mid else ""),
        MAIL, ["Attiva la verifica in due passaggi sul tuo account Google.",
               "Apri «Password per le app», creane una chiamata NEXUS e copia le 16 lettere.",
               "Incollale qui. Non usare la password normale di Google."],
        "https://myaccount.google.com/apppasswords"),
    "icloud_mail": service("iCloud Mail", "Posta", "Email non lette", imap_reader("imap.mail.me.com", lambda mid: "https://www.icloud.com/mail"),
        MAIL, ["Apri il tuo account Apple, sezione «Accesso e sicurezza».", "Crea una password specifica per app e incollala qui."],
        "https://account.apple.com"),
    "yahoo_mail": service("Yahoo Mail", "Posta", "Email non lette", imap_reader("imap.mail.yahoo.com", lambda mid: "https://mail.yahoo.com"),
        MAIL, ["Apri la sicurezza dell’account Yahoo.", "Genera una password per l’app e incollala qui."],
        "https://login.yahoo.com/account/security"),
    "google_calendar": service("Google Calendar", "Calendari", SOON, read_ics, ICS,
        ["Dal computer apri le impostazioni di Google Calendar e scegli il calendario.",
         "In «Integra calendario» copia l’«Indirizzo segreto in formato iCal»."],
        "https://calendar.google.com/calendar/r/settings", "event"),
    "outlook_calendar": service("Outlook Calendar", "Calendari", SOON, read_ics, ICS,
        ["Nelle impostazioni di Outlook apri Calendario, poi «Calendari condivisi».", "Pubblica il calendario e copia il link ICS."],
        "https://outlook.live.com/calendar/", "event"),
    "apple_calendar": service("Calendario Apple", "Calendari", SOON, read_ics, ICS,
        ["Nell’app Calendario apri i dettagli del calendario e attiva «Calendario pubblico».",
         "Copia il link webcal. Chi ha quel link può leggere il calendario."],
        "https://www.icloud.com/calendar", "event"),
    "other_calendar": service("Altro calendario", "Calendari", SOON, read_ics, ICS,
        ["Va bene qualsiasi link iCal (.ics): scuola, Moodle, squadra, turni."], "", "event"),
    "ticktick": service("TickTick", "Attività", "Task, liste e scadenze", read_ticktick, TOKEN,
        ["Apri TickTick sul web e clicca sul tuo avatar.", "Vai in Impostazioni, Account, «API Token», crealo e copialo qui."],
        "https://ticktick.com/webapp/", "task"),
    "todoist": service("Todoist", "Attività", "Attività aperte per scadenza", read_todoist, TOKEN,
        ["Apri Impostazioni, Integrazioni, Sviluppatore.", "Copia il token API."],
        "https://app.todoist.com/app/settings/integrations/developer", "task"),
    "trello": service("Trello", "Attività", "Schede assegnate a te", read_trello,
        [field("key", "Chiave API", False), field("token", "Token")],
        ["Crea un Power-Up personale e genera la chiave API.",
         "Dalla stessa pagina autorizza il token e copia entrambi."],
        "https://trello.com/power-ups/admin", "task"),
    "notion": service("Notion", "Note e lavoro", "Pagine modificate di recente", read_notion, TOKEN,
        ["Crea un’integrazione interna con permesso di lettura e copia il token.",
         "In Notion collega l’integrazione alle pagine che vuoi vedere."],
        "https://www.notion.so/profile/integrations", "note"),
    "github": service("GitHub", "Note e lavoro", "Issue e pull request aperte", read_github, TOKEN,
        ["Crea un token con accesso in sola lettura a Issues e Pull requests."],
        "https://github.com/settings/personal-access-tokens/new", "task"),
    "rss": service("Feed RSS", "Notizie", "Ultimi articoli", read_rss, [field("url", "Indirizzo del feed", False)],
        ["Incolla il link RSS o Atom di un sito, blog o podcast."], "", "idea"),
}


def _key(sid):
    return "ticktick" if sid == "ticktick" else "app:" + sid


def _service(sid):
    if sid not in SERVICES:
        raise HTTPException(404, "Applicazione sconosciuta")
    return SERVICES[sid]


def _read(spec, fields):
    try:
        return spec["reader"](fields)
    except (Rejected, ticktick.AuthError):
        raise HTTPException(424, f"{spec['name']} ha rifiutato l’accesso. Controlla i dati inseriti e i permessi.")
    except httpx.HTTPError:
        raise HTTPException(502, f"{spec['name']} non è raggiungibile. Riprova.")
    except (KeyError, TypeError, AttributeError, ValueError):
        raise HTTPException(502, f"{spec['name']} ha dato una risposta inattesa.")


class Credentials(BaseModel):
    fields: dict[str, str] = Field(max_length=4)


@router.get("")
def catalog(db: Session = Depends(get_db)):
    saved = set(db.scalars(select(IntegrationToken.provider)))
    return [{"id": sid, **{k: v for k, v in s.items() if k != "reader"},
             "connected": _key(sid) in saved or (sid == "ticktick" and bool(ticktick._env_token())),
             "managed": sid == "ticktick" and _key(sid) not in saved and bool(ticktick._env_token())}
            for sid, s in SERVICES.items()]


@router.put("/{sid}")
def connect(sid: str, body: Credentials, db: Session = Depends(get_db)):
    spec = _service(sid)
    fields = {}
    for f in spec["fields"]:
        value = body.fields.get(f["name"], "").strip()
        if not value or len(value) > 1200 or re.search(r'[\x00-\x1f\x7f"\\]', value) or not value.isascii():
            raise HTTPException(400, f"Controlla il campo «{f['label']}».")
        if f["kind"] == "email" and not re.fullmatch(r"[^\s@()<>{}%*]+@[^\s@()<>{}%*]+\.[^\s@()<>{}%*]+", value):
            raise HTTPException(400, "Inserisci un indirizzo email completo.")
        fields[f["name"]] = value
    found = _read(spec, fields)  # salva soltanto credenziali che funzionano davvero
    secret = fields["token"] if sid == "ticktick" else json.dumps(fields)
    db.merge(IntegrationToken(provider=_key(sid), access_token=seal(secret)))
    db.commit()
    return {"ok": True, "found": len(found)}


@router.get("/{sid}/items")
def items(sid: str, db: Session = Depends(get_db)):
    spec = _service(sid)
    if sid == "ticktick":
        fields = {"token": ticktick._token(db)}
    else:
        row = db.get(IntegrationToken, _key(sid))
        if row is None:
            raise HTTPException(404, f"{spec['name']} non è collegato.")
        fields = json.loads(unseal(row.access_token))
    # Identificativo stabile: salvare due volte lo stesso elemento non crea doppioni nell'Inbox.
    return [{**i, "request_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"nexus:{sid}:{i['key']}"))}
            for i in _read(spec, fields)]


@router.delete("/{sid}", status_code=204)
def disconnect(sid: str, db: Session = Depends(get_db)):
    _service(sid)
    row = db.get(IntegrationToken, _key(sid))
    if row:
        db.delete(row)
        db.commit()
