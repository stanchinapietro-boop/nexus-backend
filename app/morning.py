"""Buongiorno: quando la sveglia si ferma, l'iPhone avvisa NEXUS e NEXUS manda le cose da fare."""
import hashlib
import hmac
import re
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import DateTime, String, Text, delete, or_, select, update
from sqlalchemy.orm import Mapped, Session, mapped_column

from . import ticktick, webpush
from .daily import DailyLog, agenda, upsert, zone_of
from .db import Base, get_db
from .notifications import Notification
from .vault import seal, unseal

router = APIRouter(prefix="/api/morning", tags=["morning"])
# Chiamato da Comandi Rapidi senza sessione: autorizza solo il token della sveglia.
alarm_router = APIRouter(prefix="/api/morning", tags=["morning"])
FROM_HOUR, UNTIL_HOUR = 3, 14  # una sveglia del pomeriggio non è un buongiorno
MAX_SINGLE = 5
DAY_NAMES = ("lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica")
ICONS = {"event": "📅", "lesson": "🎓", "task": "✅", "workout": "💪", "exam": "📝", "goal": "🎯", "ticktick": "✅", "habit": "🔁"}


class Morning(Base):
    __tablename__ = "life_morning"
    id: Mapped[int] = mapped_column(primary_key=True)
    enabled: Mapped[bool] = mapped_column(default=True)
    each: Mapped[bool] = mapped_column(default=True)
    timezone: Mapped[str] = mapped_column(String(80), default="Europe/Rome")
    push_key: Mapped[str | None] = mapped_column(String(2000))
    alarm_hash: Mapped[str | None] = mapped_column(String(64))
    last_day: Mapped[date | None]
    cron_hash: Mapped[str | None] = mapped_column(String(64))
    health_hash: Mapped[str | None] = mapped_column(String(64))
    health_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PushDevice(Base):
    __tablename__ = "life_push_devices"
    id: Mapped[int] = mapped_column(primary_key=True)
    endpoint: Mapped[str] = mapped_column(Text, unique=True)
    p256dh: Mapped[str] = mapped_column(String(120))
    auth: Mapped[str] = mapped_column(String(60))
    name: Mapped[str] = mapped_column(String(60), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


def settings(db: Session) -> Morning:
    row = db.get(Morning, 1)
    if row is None or row.push_key is None:
        if row is None:
            upsert(db, Morning, {"id": 1}, {"timezone": "Europe/Rome"})
        # Condizionale: due prime visite contemporanee non devono generare due identità push.
        db.execute(update(Morning).where(Morning.id == 1, Morning.push_key.is_(None))
                   .values(push_key=seal(webpush.new_private_key())))
        db.commit()
        row = db.get(Morning, 1, populate_existing=True)
    return row


class SettingsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    each: bool
    timezone: str = Field(max_length=80)


class DeviceKeys(BaseModel):
    p256dh: str = Field(max_length=120)
    auth: str = Field(max_length=60)


class DeviceIn(BaseModel):
    endpoint: str = Field(max_length=2000)
    keys: DeviceKeys
    name: str = Field(default="", max_length=60)

    @field_validator("endpoint")
    @classmethod
    def known_service(cls, value):
        if not webpush.allowed_endpoint(value):
            raise ValueError("Servizio push non riconosciuto")
        return value

    @field_validator("keys")
    @classmethod
    def usable(cls, value):
        try:
            webpush.encrypt(b"", value.p256dh, value.auth)
            if len(webpush.unb64(value.auth)) != 16:
                raise ValueError()
        except Exception:
            raise ValueError("Chiavi push non valide") from None
        return value


@router.get("")
def read_settings(db: Session = Depends(get_db)):
    row = settings(db)
    public = webpush.b64(webpush.public_bytes(webpush.load_private_key(unseal(row.push_key)).public_key()))
    devices = db.scalars(select(PushDevice).order_by(PushDevice.id)).all()
    return {"enabled": row.enabled, "each": row.each, "timezone": row.timezone, "public_key": public,
            "alarm_ready": row.alarm_hash is not None, "last_day": row.last_day,
            "health_ready": row.health_hash is not None, "health_at": row.health_at,
            "devices": [{"id": d.id, "name": d.name, "created_at": d.created_at, "endpoint": d.endpoint} for d in devices]}


@router.put("", status_code=204)
def save_settings(body: SettingsIn, db: Session = Depends(get_db)):
    zone_of(body.timezone)
    settings(db)
    db.execute(update(Morning).where(Morning.id == 1).values(**body.model_dump()))
    db.commit()


@router.post("/devices", status_code=201)
def add_device(body: DeviceIn, db: Session = Depends(get_db)):
    upsert(db, PushDevice, {"endpoint": body.endpoint}, {"p256dh": body.keys.p256dh, "auth": body.keys.auth, "name": body.name,
                                                       "created_at": datetime.now(timezone.utc)})
    return {"ok": True}


@router.delete("/devices/{device_id}", status_code=204)
def remove_device(device_id: int, db: Session = Depends(get_db)):
    db.execute(delete(PushDevice).where(PushDevice.id == device_id))
    db.commit()


def issue(db: Session, column: str) -> dict:
    """Il codice si vede una volta sola: nel database resta l'impronta. Rigenerarlo annulla il precedente."""
    settings(db)
    token = secrets.token_urlsafe(32)
    db.execute(update(Morning).where(Morning.id == 1).values({column: hashlib.sha256(token.encode()).hexdigest()}))
    db.commit()
    return {"token": token}


@router.post("/token", status_code=201)
def new_token(db: Session = Depends(get_db)):
    return issue(db, "alarm_hash")


@router.post("/token/health", status_code=201)
def new_health_token(db: Session = Depends(get_db)):
    """Separato dalla sveglia: collegare Salute non interrompe il buongiorno già configurato."""
    return issue(db, "health_hash")


def plural(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


def compose(db: Session, day: date, tz) -> tuple[dict, list[dict]]:
    data = agenda(db, day, tz)
    todo = [item for item in data["items"] if not item["done"]]
    try:
        seen = {item["title"].casefold() for item in todo}
        for task in ticktick.list_tasks(db)["tasks"]:
            if task["due_date"] and task["due_date"] <= day.isoformat() and task["title"].casefold() not in seen:
                todo.append({"key": f"tt-{task['project_id']}-{task['id']}", "kind": "ticktick", "title": task["title"], "to": "/tasks", "time": None,
                             "end": None, "late": task["overdue"], "detail": task["project_name"]})
    except HTTPException:
        pass  # TickTick scollegato o irraggiungibile: il buongiorno parte comunque
    order = {key: position for position, key in enumerate(data["priorities"])}
    top = sorted((item for item in todo if item["key"] in order), key=lambda item: order[item["key"]])
    habits = [habit for habit in data["habits"] if not habit["done"]]
    lines = [f"⭐ {item['title']}" for item in top]
    for item in todo:
        if item["key"] not in order:
            lines.append(" ".join(filter(None, (item["time"] or ICONS[item["kind"]], item["title"], "(in ritardo)" if item["late"] else ""))))
    if habits:
        lines.append("🔁 " + ", ".join(habit["title"] for habit in habits[:4]) + ("…" if len(habits) > 4 else ""))
    counts = [plural(len(todo), "cosa da fare", "cose da fare")] if todo else []
    if habits:
        counts.append(plural(len(habits), "abitudine", "abitudini"))
    shown = lines[:7]
    if len(lines) > 7:
        shown.append(f"… e altre {len(lines) - 7}")
    summary = {"title": f"Buongiorno! {DAY_NAMES[day.weekday()].capitalize()} {day.day}: " + (" e ".join(counts) or "giornata libera"),
               "body": "\n".join(shown) or "Nessun impegno in programma. Scegli tu le tre priorità di oggi.",
               "url": "/today", "tag": "nexus-morning"}
    ordered = top + [item for item in todo if item["key"] not in order]
    single = [{"title": f"{item['time']} · {item['title']}" if item["time"] else f"{ICONS[item['kind']]} {item['title']}",
               "body": item["detail"] or ("In ritardo" if item["late"] else "Da fare oggi"), "url": item["to"],
               "tag": "nexus-" + item["key"]} for item in ordered[:MAX_SINGLE]]
    return summary, single


def deliver(db: Session, messages: list[dict], private: str) -> int:
    """Invia ai dispositivi registrati, elimina quelli revocati, restituisce quanti hanno ricevuto il primo avviso."""
    devices = [(d.id, d.endpoint, d.p256dh, d.auth) for d in db.scalars(select(PushDevice))]

    def push(device):
        first = webpush.send(*device[1:], messages[0], private)
        if 200 <= first < 300:
            for message in messages[1:]:
                webpush.send(*device[1:], message, private)
        return device[0], first

    if not devices:
        return 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(push, devices))
    gone = [device_id for device_id, status in results if status in (404, 410)]
    if gone:
        db.execute(delete(PushDevice).where(PushDevice.id.in_(gone)))
        db.commit()
    return sum(200 <= status < 300 for _, status in results)


@router.post("/test")
def test_push(db: Session = Depends(get_db)):
    """Anteprima reale con i dati di oggi. Non consuma il buongiorno della giornata."""
    row = settings(db)
    tz = zone_of(row.timezone)
    summary, single = compose(db, datetime.now(tz).date(), tz)
    messages = [summary, *(single if row.each else [])]
    return {"sent": deliver(db, messages, unseal(row.push_key)), "title": summary["title"], "body": summary["body"]}


def now_in(tz) -> datetime:
    return datetime.now(tz)


def bearer(authorization: str) -> str:
    return hashlib.sha256(authorization.removeprefix("Bearer ").strip().encode()).hexdigest()


def phone(authorization: str = Header(default="", max_length=200), db: Session = Depends(get_db)) -> Morning:
    row = db.get(Morning, 1)
    if row is None or row.alarm_hash is None or not hmac.compare_digest(bearer(authorization), row.alarm_hash):
        raise HTTPException(401, "Token della sveglia non valido")
    return row


def health_phone(authorization: str = Header(default="", max_length=200), db: Session = Depends(get_db)) -> Morning:
    """Accetta il codice di Salute; quello della sveglia resta valido per chi l'aveva già collegato."""
    row, given = db.get(Morning, 1), bearer(authorization)
    if row is None or not any(known and hmac.compare_digest(given, known) for known in (row.health_hash, row.alarm_hash)):
        raise HTTPException(401, "Codice di Salute non valido")
    return row


def total(values):
    return sum(values)


def mean(values):
    return sum(values) / len(values)


# campo inviato: (colonna, moltiplicatore, minimo, massimo, come riunire più campioni, nome leggibile)
MEASURES = {
    "steps": ("steps", 1, 0, 200000, total, "passi"),
    "distance_km": ("distance_meters", 1000, 0, 300000, total, "km"),
    "flights": ("flights", 1, 0, 2000, total, "piani di scale"),
    "heart_rate": ("heart_rate", 1, 20, 250, mean, "battito medio"),
    "heart_min": ("heart_min", 1, 20, 250, min, "battito minimo"),
    "heart_max": ("heart_max", 1, 20, 250, max, "battito massimo"),
    "sleep_minutes": ("sleep_minutes", 1, 0, 1440, total, "sonno"),
    "move_minutes": ("move_minutes", 1, 0, 1440, total, "movimento"),
    "weight_kg": ("weight_grams", 1000, 20000, 400000, mean, "peso"),
}
NUMBER = re.compile(r"[-+]?\d+(?:[.,]\d+)*")


def numbers(name: str, value) -> list[float]:
    """Comandi Rapidi invia numeri, testi come «5,3 km» o elenchi di campioni, uno per riga."""
    if isinstance(value, bool):
        raise ValueError(name)
    if value is None or isinstance(value, (int, float)):
        return [] if value is None else [float(value)]
    parts = value if isinstance(value, list) else str(value).splitlines()
    if isinstance(value, list):
        return [number for part in parts if not isinstance(part, (list, dict)) for number in numbers(name, part)]
    found = []
    for part in filter(None, (part.strip() for part in parts)):
        match = NUMBER.match(part)
        if match is None:
            raise ValueError(name)
        text = match[0]
        if name in ("steps", "flights") and re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", text):
            text = re.sub(r"[.,]", "", text)  # «8.432» passi sono migliaia, non decimali
        elif "," in text and "." in text:
            text = text.replace("." if text.rfind(",") > text.rfind(".") else ",", "").replace(",", ".")
        else:
            text = text.replace(",", ".")
        found.append(float(text))
    return found


class HealthIn(BaseModel):
    """Misure lette da Apple Salute con Comandi Rapidi. Chi non le ha, non le invia o le lascia vuote."""
    model_config = ConfigDict(extra="forbid")
    day: date | None = None
    steps: Any = None
    distance_km: Any = None
    flights: Any = None
    heart_rate: Any = None
    heart_min: Any = None
    heart_max: Any = None
    sleep_minutes: Any = None
    move_minutes: Any = None
    weight_kg: Any = None


@alarm_router.post("/health")
def import_health(body: HealthIn, row: Morning = Depends(health_phone), db: Session = Depends(get_db)):
    received, wrong = {}, []
    for name, (column, factor, low, high, gather, label) in MEASURES.items():
        try:
            found = numbers(name, getattr(body, name))
            if not found:
                continue
            value = gather(found) * factor
            if not low <= value <= high:  # scarta anche NaN e infinito
                raise ValueError(name)
            received[column] = (round(value), label)
        except (ValueError, OverflowError):
            wrong.append(label)
    if not received:
        raise HTTPException(422, "Misure non leggibili: " + ", ".join(wrong) if wrong else "Nessuna misura ricevuta. Controlla i permessi di Salute in Comandi Rapidi.")
    now = now_in(zone_of(row.timezone))
    day = body.day or now.date()
    old = db.get(DailyLog, day)
    # Un valore scritto a mano vince sempre su quello importato.
    values = {column: value for column, (value, _) in received.items()
              if old is None or getattr(old, column) in (None, 0) or column in old.imported}
    if values:
        upsert(db, DailyLog, {"day": day}, {**values, "imported": sorted({*(old.imported if old else []), *values})})
    db.execute(update(Morning).where(Morning.id == 1).values(health_at=now.astimezone(timezone.utc)))
    db.commit()
    message = "Salvati: " + ", ".join(received[column][1] for column in values) if values else "Nessuna novità: valgono i valori scritti a mano"
    return {"day": day, "saved": sorted(values), "message": message + (". Non leggibili: " + ", ".join(wrong) if wrong else "") + "."}


@alarm_router.post("/alarm")
def alarm(row: Morning = Depends(phone), db: Session = Depends(get_db)):
    if not row.enabled:
        return {"sent": 0, "status": "disabled", "title": "", "body": ""}
    tz = zone_of(row.timezone)
    now = now_in(tz)
    if not FROM_HOUR <= now.hour < UNTIL_HOUR:
        return {"sent": 0, "status": "outside_morning", "title": "", "body": ""}
    day, previous = now.date(), row.last_day
    # Prenotazione atomica: rinvii e sveglie multiple producono un solo buongiorno al giorno.
    claimed = db.scalar(update(Morning).where(Morning.id == 1, or_(Morning.last_day.is_(None), Morning.last_day != day))
                        .values(last_day=day).returning(Morning.id))
    db.commit()
    if claimed is None:
        return {"sent": 0, "status": "already_sent", "title": "", "body": ""}
    try:
        summary, single = compose(db, day, tz)
        db.add(Notification(category="automation", title=summary["title"][:200], message=summary["body"][:500]))
        db.commit()
    except Exception:
        db.rollback()
        db.execute(update(Morning).where(Morning.id == 1).values(last_day=previous))
        db.commit()
        raise
    sent = deliver(db, [summary, *(single if row.each else [])], unseal(row.push_key))
    # Senza push consegnate, Comandi Rapidi può mostrare lui stesso titolo e testo.
    return {"sent": sent, "status": "sent" if sent else "no_device", "title": summary["title"], "body": summary["body"]}
