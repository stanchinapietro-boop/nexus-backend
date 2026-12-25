"""Automazioni personali eseguite dal server.

Un cron chiama /api/jobs/tick ogni cinque minuti. Ogni automazione ha uno «slot» unico (di solito il giorno
locale): la riga in life_automation_runs lo prenota in modo atomico, quindi due chiamate non inviano due volte."""
import hashlib
import hmac
import logging

from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import DateTime, String, UniqueConstraint, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from . import insights, morning
from .academic import StudyTask
from .daily import agenda, upsert, zone_of
from .db import Base, get_db
from .events import PersonalEvent
from .morning import DAY_NAMES, Morning, PushDevice, plural
from .notifications import Notification
from .vault import unseal

log = logging.getLogger("nexus.automations")
router = APIRouter(prefix="/api/personal-automations", tags=["automations"])
jobs_router = APIRouter(prefix="/api/jobs", tags=["automations"])  # autorizza solo il token del cron
Kind = Literal["morning", "evening", "weekly", "deadlines", "habits", "conflicts", "overdue", "events"]
MAX_ATTEMPTS = 4
RETRY_AFTER = timedelta(minutes=5)
GRACE = timedelta(hours=3)  # un server fermo a lungo non deve inviare il riepilogo del mattino a sera
EVERY_DAY = "0,1,2,3,4,5,6"
# kind: (titolo, descrizione, attiva, orario, giorni, anticipo)
DEFAULTS = {
    "morning": ("Briefing del mattino", "Impegni, attività, scadenze, priorità e abitudini di oggi.", True, "07:00", EVERY_DAY, 0),
    "evening": ("Riepilogo serale", "Cosa hai fatto, cosa resta aperto e cosa ti aspetta domani.", False, "21:30", EVERY_DAY, 0),
    "weekly": ("Revisione settimanale", "Il bilancio della settimana e quella che arriva.", False, "18:00", "6", 0),
    "deadlines": ("Scadenze in arrivo", "Attività, obiettivi e documenti che scadono presto.", False, "09:00", EVERY_DAY, 3),
    "habits": ("Abitudini non completate", "Solo se ne manca almeno una.", False, "20:00", EVERY_DAY, 0),
    "conflicts": ("Impegni sovrapposti", "Solo se due impegni di oggi o domani si accavallano.", False, "19:00", EVERY_DAY, 0),
    "overdue": ("Attività in ritardo", "Solo se ce ne sono, con quella più urgente per prima.", False, "18:30", EVERY_DAY, 0),
    "events": ("Prima di ogni impegno", "Un avviso poco prima dell’inizio.", False, "00:00", EVERY_DAY, 30),
}


class Automation(Base):
    __tablename__ = "life_automations"
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    enabled: Mapped[bool]
    at: Mapped[str] = mapped_column(String(5))
    days: Mapped[str] = mapped_column(String(20))
    lead: Mapped[int] = mapped_column(default=0)
    brief: Mapped[bool] = mapped_column(default=False)


class AutomationRun(Base):
    __tablename__ = "life_automation_runs"
    __table_args__ = (UniqueConstraint("kind", "slot"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    slot: Mapped[str] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(12))
    attempts: Mapped[int] = mapped_column(default=1)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    detail: Mapped[str] = mapped_column(String(300), default="")


class AutomationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    at: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    days: list[Annotated[int, Field(ge=0, le=6)]] = Field(min_length=1, max_length=7)
    lead: int = Field(default=0, ge=0, le=1440)
    brief: bool = False


def rules(db: Session) -> dict[str, Automation]:
    saved = {row.kind: row for row in db.scalars(select(Automation))}
    return {kind: saved.get(kind) or Automation(kind=kind, enabled=on, at=at, days=days, lead=lead, brief=False)
            for kind, (_, _, on, at, days, lead) in DEFAULTS.items()}


def rule_out(row: Automation) -> dict:
    title, description = DEFAULTS[row.kind][:2]
    return {"kind": row.kind, "title": title, "description": description, "enabled": row.enabled, "at": row.at,
            "days": [int(x) for x in row.days.split(",")], "lead": row.lead, "brief": row.brief}


@router.get("")
def overview(db: Session = Depends(get_db)):
    runs = db.scalars(select(AutomationRun).order_by(AutomationRun.started_at.desc(), AutomationRun.id.desc()).limit(30)).all()
    row = morning.settings(db)
    return {"rules": [rule_out(rule) for rule in rules(db).values()], "timezone": row.timezone, "scheduled": row.cron_hash is not None,
            "devices": db.scalar(select(func.count(PushDevice.id))),
            "runs": [{"id": r.id, "kind": r.kind, "title": DEFAULTS[r.kind][0] if r.kind in DEFAULTS else r.kind, "status": r.status,
                      "attempts": r.attempts, "started_at": insights.utc(r.started_at), "detail": r.detail} for r in runs]}


@router.put("/{kind}")
def save(kind: Kind, body: AutomationIn, db: Session = Depends(get_db)):
    if kind == "events" and not 5 <= body.lead <= 1440:
        raise HTTPException(422, "L’anticipo deve essere tra 5 minuti e un giorno")
    if kind == "deadlines" and not 1 <= body.lead <= 30:
        raise HTTPException(422, "L’anticipo deve essere tra 1 e 30 giorni")
    upsert(db, Automation, {"kind": kind}, {**body.model_dump(exclude={"days"}), "days": ",".join(map(str, sorted(set(body.days))))})
    return rule_out(db.get(Automation, kind, populate_existing=True))


def message(title: str, lines: list[str], url: str, kind: str) -> dict:
    shown = lines[:7] + ([f"… e altre {len(lines) - 7}"] if len(lines) > 7 else [])
    return {"title": title, "body": "\n".join(shown), "url": url, "tag": "nexus-" + kind}


def evening(db, day, tz):
    data = agenda(db, day, tz)
    doable = [item for item in data["items"] if item["kind"] in ("task", "workout")] + data["habits"]
    done, left = sum(item["done"] for item in doable), [item["title"] for item in doable if not item["done"]]
    tomorrow = agenda(db, day + timedelta(days=1), tz)["items"]
    lines = [f"✅ {done} di {len(doable)} completate"] if doable else []
    if left:
        lines.append("◻️ Aperte: " + ", ".join(left[:3]) + ("…" if len(left) > 3 else ""))
    lines += [f"🌙 Domani {item['time'] or ''} {item['title']}".replace("  ", " ") for item in tomorrow if not item["late"]][:4]
    return message("La tua giornata in breve", lines, "/today", "evening") if lines else None


def weekly(db, day, tz):
    first = day - timedelta(days=6)
    start, end = insights.bounds(first, tz, 7)
    tasks = db.scalar(select(func.count(StudyTask.id)).where(StudyTask.completed_at >= start, StudyTask.completed_at < end))
    habits = [row for row in insights.habit_stats(db, first, day) if row["planned"]]
    lines = [f"✅ {plural(tasks, 'attività completata', 'attività completate')}"] if tasks else []
    if habits:
        planned, done = sum(row["planned"] for row in habits), sum(row["done"] for row in habits)
        lines.append(f"🔁 Abitudini: {done} su {planned} ({round(done / planned * 100)}%)")
    upcoming, stop = insights.bounds(day + timedelta(days=1), tz, 7)
    events = db.scalar(select(func.count(PersonalEvent.id)).where(PersonalEvent.starts_at >= upcoming, PersonalEvent.starts_at < stop))
    if events:
        lines.append(f"📅 {plural(events, 'impegno', 'impegni')} nei prossimi 7 giorni")
    due = insights.deadlines(db, day, 7)
    if due:
        lines.append(f"⏳ {plural(len(due), 'scadenza', 'scadenze')}: {due[0]['title']}")
    return message("Revisione della settimana", lines, "/analytics", "weekly") if lines else None


def compose(kind: str, rule: Automation, db: Session, day: date, tz) -> list[dict]:
    """Messaggi da inviare. Vuoto quando non c'è nulla di utile da dire."""
    if kind == "morning":
        summary, single = morning.compose(db, day, tz)
        if rule.brief:
            lines = summary["body"].split("\n")
            summary["body"] = "\n".join(lines[:3])
            return [summary]
        focus = next((row for row in insights.priorities(db, day) if row["reasons"] and not row["blocked"]), None)
        if focus and "⭐" not in summary["body"]:
            summary["body"] += f"\n💡 Parti da «{focus['title']}»: {focus['reasons'][0]}"
        due = insights.deadlines(db, day, 3)
        if due:
            summary["body"] += "\n⏳ In arrivo: " + ", ".join(f"{row['title']} ({insights.when(row['days'])})" for row in due[:2])
        return [summary, *(single if db.get(Morning, 1).each else [])]
    if kind in ("evening", "weekly"):
        found = (evening if kind == "evening" else weekly)(db, day, tz)
        return [found] if found else []
    if kind == "deadlines":
        rows = [row for row in insights.deadlines(db, day, rule.lead) if row["days"] <= rule.lead or (row["kind"] == "Documento" and row["days"] in (7, 14, 30))]
        return [message(plural(len(rows), "scadenza in arrivo", "scadenze in arrivo"), [f"⏳ {row['title']}: {insights.when(row['days'])}" for row in rows], rows[0]["to"], kind)] if rows else []
    if kind == "habits":
        rows = [row for row in agenda(db, day, tz)["habits"] if not row["done"]]
        return [message(plural(len(rows), "abitudine da completare", "abitudini da completare"),
                        [f"🔁 {row['title']}" + (f" (serie di {row['streak']} giorni)" if row["streak"] > 1 else "") for row in rows], "/today", kind)] if rows else []
    if kind == "conflicts":
        rows = insights.conflicts(db, day, tz)
        return [message("Impegni sovrapposti", [f"⚠️ {row['at']}: {row['first']} e {row['second']}" for row in rows], rows[0]["to"], kind)] if rows else []
    rows = [row for row in insights.priorities(db, day) if row["due"] and row["due"] < day]
    return [message(plural(len(rows), "attività in ritardo", "attività in ritardo"), [f"❗ {row['title']}: {row['reasons'][0]}" for row in rows], "/academic?sezione=agenda", "overdue")] if rows else []


def claim(db: Session, kind: str, slot: str, now: datetime) -> int | None:
    """Prenota lo slot, oppure riprende un tentativo fallito o interrotto dopo l'attesa."""
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    fresh = db.scalar(insert(AutomationRun).values(kind=kind, slot=slot, status="running", attempts=1, started_at=now, detail="")
                      .on_conflict_do_nothing(index_elements=["kind", "slot"]).returning(AutomationRun.id))
    if fresh is None:
        fresh = db.scalar(update(AutomationRun).where(
            AutomationRun.kind == kind, AutomationRun.slot == slot, AutomationRun.attempts < MAX_ATTEMPTS,
            or_(AutomationRun.status == "failed", AutomationRun.status == "running"), AutomationRun.started_at <= now - RETRY_AFTER)
            .values(status="running", attempts=AutomationRun.attempts + 1, started_at=now).returning(AutomationRun.id)
            .execution_options(synchronize_session=False))
    db.commit()
    return fresh


def finish(db: Session, run: int, status: str, detail: str = "") -> None:
    db.execute(update(AutomationRun).where(AutomationRun.id == run).values(status=status, detail=detail[:300], finished_at=datetime.now(timezone.utc)))
    db.commit()


def execute(db: Session, kind: str, slot: str, now: datetime, build) -> str | None:
    run = claim(db, kind, slot, now)
    if run is None:
        return None
    try:
        messages = build()
        if not messages:
            finish(db, run, "empty")
            return "empty"
        # L'avviso nell'app nasce al primo tentativo: un nuovo invio push non lo duplica.
        if db.scalar(select(AutomationRun.attempts).where(AutomationRun.id == run)) == 1:
            db.add(Notification(category="automation", title=messages[0]["title"][:200], message=messages[0]["body"][:500]))
            db.commit()
        devices = db.scalar(select(func.count(PushDevice.id)))
        sent = morning.deliver(db, messages, unseal(morning.settings(db).push_key)) if devices else 0
        remaining = db.scalar(select(func.count(PushDevice.id)))
        status = "sent" if sent else "failed" if remaining else "no_device"
        finish(db, run, status, messages[0]["title"] if status != "failed" else "Servizio push non raggiungibile")
        return status
    except Exception as error:
        db.rollback()
        # Il registro conserva solo il tipo di errore: niente contenuti personali.
        log.error("automation %s failed: %s", kind, type(error).__name__)
        finish(db, run, "failed", type(error).__name__)
        return "failed"


def run_due(db: Session, now: datetime) -> dict[str, str]:
    row = morning.settings(db)
    tz = zone_of(row.timezone)
    local, results = now.astimezone(tz), {}
    for kind, rule in rules(db).items():
        if not rule.enabled:
            continue
        if kind == "events":
            for event in db.scalars(select(PersonalEvent).where(PersonalEvent.starts_at > now, PersonalEvent.starts_at <= now + timedelta(minutes=rule.lead)).limit(20)).all():
                begun = insights.utc(event.starts_at)
                text = {"title": f"{begun.astimezone(tz):%H:%M} · {event.title}", "body": event.location or f"Inizia tra {max(1, round((begun - now).total_seconds() / 60))} minuti",
                        "url": f"/calendar?evento={event.id}", "tag": f"nexus-event-{event.id}"}
                status = execute(db, kind, f"{event.id}@{begun.isoformat()}", now, lambda text=text: [text])
                if status:
                    results[f"events:{event.id}"] = status
            continue
        day = local.date()
        due = datetime.combine(day, datetime.strptime(rule.at, "%H:%M").time(), tz)
        if str(day.weekday()) not in rule.days.split(",") or not due <= local < due + GRACE:
            continue
        slot = day.isoformat()
        if kind == "morning":
            # Sveglia dell'iPhone e orario fisso condividono lo stesso «già inviato oggi».
            if not row.enabled or row.last_day == day:
                continue
        status = execute(db, kind, slot, now, lambda kind=kind, rule=rule: compose(kind, rule, db, day, tz))
        if status:
            results[kind] = status
            if kind == "morning" and status in ("sent", "no_device"):
                db.execute(update(Morning).where(Morning.id == 1).values(last_day=day))
                db.commit()
    return results


def clock() -> datetime:
    return datetime.now(timezone.utc)


@jobs_router.post("/tick")
def tick(authorization: str = Header(default="", max_length=200), db: Session = Depends(get_db)):
    row = db.get(Morning, 1)
    given = hashlib.sha256(authorization.removeprefix("Bearer ").strip().encode()).hexdigest()
    if row is None or row.cron_hash is None or not hmac.compare_digest(given, row.cron_hash):
        raise HTTPException(401, "Token non valido")
    now = clock()
    results = run_due(db, now)
    db.execute(delete(AutomationRun).where(AutomationRun.started_at < now - timedelta(days=90)))
    db.commit()
    return {"ran": results}
