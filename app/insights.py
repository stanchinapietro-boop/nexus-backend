"""Priorità spiegabili, scadenze e andamento del benessere. Solo dati reali: ciò che manca resta None."""
from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from .academic import AcademicExam, StudyTask, TaskMeta
from .daily import DailyLog, upsert, zone_of
from .db import Base, get_db
from .documents import Document
from .events import PersonalEvent
from .life_resources import GoalMilestone, Habit, HabitLog, PersonalGoal, Workout
from .planner import Placement
from .projects import Project

router = APIRouter(prefix="/api/insights", tags=["insights"])
HEALTH = ("distance_meters", "flights", "heart_rate", "heart_min", "heart_max")
MIN_DAYS = 3  # sotto questa soglia una media sarebbe fuorviante


class Targets(Base):
    __tablename__ = "life_targets"
    id: Mapped[int] = mapped_column(primary_key=True)
    water: Mapped[int] = mapped_column(default=8)
    move_minutes: Mapped[int] = mapped_column(default=30)
    sleep_minutes: Mapped[int] = mapped_column(default=480)
    steps: Mapped[int] = mapped_column(default=8000)


class TargetsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    water: int = Field(ge=1, le=30)
    move_minutes: int = Field(ge=1, le=1440)
    sleep_minutes: int = Field(ge=60, le=1440)
    steps: int = Field(ge=100, le=200000)


def read_targets(db: Session) -> dict:
    row = db.get(Targets, 1)
    return {"water": row.water, "move_minutes": row.move_minutes, "sleep_minutes": row.sleep_minutes, "steps": row.steps} if row else {
        "water": 8, "move_minutes": 30, "sleep_minutes": 480, "steps": 8000}


@router.put("/targets")
def save_targets(body: TargetsIn, db: Session = Depends(get_db)):
    upsert(db, Targets, {"id": 1}, body.model_dump())
    return read_targets(db)


def when(days: int) -> str:
    if days < 0:
        return "scaduta ieri" if days == -1 else f"scaduta da {-days} giorni"
    return ("scade oggi", "scade domani")[days] if days < 2 else f"scade tra {days} giorni"


def priorities(db: Session, day: date) -> list[dict]:
    """Punteggio per regole dichiarate: ogni punto ha un motivo leggibile. Cambia da solo col passare dei giorni."""
    placed = {row.key: row for row in db.scalars(select(Placement))}
    tasks = {f"school-{task.id}": (task, meta) for task, meta in db.execute(
        select(StudyTask, TaskMeta).outerjoin(TaskMeta, TaskMeta.task_id == StudyTask.id).where(StudyTask.done.is_(False)))
        if meta is None or meta.status not in ("done", "cancelled")}
    blocks: dict[str, int] = {}
    for key in tasks:
        for other in placed[key].dependencies if key in placed else []:
            blocks[other] = blocks.get(other, 0) + 1
    rows = []
    for key, (task, meta) in tasks.items():
        score, reasons = 0, []
        place = placed.get(key)
        if task.due_date:
            left = (task.due_date - day).days
            score += 50 + min(20, -2 * left) if left < 0 else next((points for limit, points in ((0, 45), (1, 36), (3, 28), (7, 18), (14, 8)) if left <= limit), 2)
            if left <= 14:
                reasons.append(when(left))
        minutes = (place.minutes if place else None) or (meta.estimated_minutes if meta else 0)
        if minutes and task.due_date:
            left = max(0, (task.due_date - day).days)
            if minutes >= 60 * (left + 1):
                score += 12
                reasons.append(f"richiede circa {minutes // 60} h e il tempo stringe")
        if meta and meta.priority == "high":
            score += 15
            reasons.append("priorità alta")
        elif meta and meta.priority == "low":
            score -= 10
        if meta and meta.urgent:
            score += 10
            reasons.append("segnata come urgente")
        if meta and meta.important:
            score += 8
            reasons.append("importante")
        if meta and meta.status == "in_progress":
            score += 5
            reasons.append("già iniziata")
        if blocks.get(key):
            score += 8 * blocks[key]
            reasons.append("sblocca un’altra attività" if blocks[key] == 1 else f"sblocca altre {blocks[key]} attività")
        waiting = [tasks[other][0].title for other in (place.dependencies if place else []) if other in tasks]
        if waiting:
            score -= 40
            reasons.append(f"prima serve «{waiting[0]}»")
        rows.append({"key": key, "title": task.title, "due": task.due_date, "score": max(0, score), "reasons": reasons, "blocked": bool(waiting)})
    return sorted(rows, key=lambda row: (-row["score"], row["due"] or date.max, row["key"]))


def deadlines(db: Session, day: date, days: int = 14) -> list[dict]:
    """Tutto ciò che scade entro la finestra, oggi escluso perché è già nel piano del giorno."""
    first, last = day + timedelta(days=1), day + timedelta(days=days)
    rows = []

    def add(kind, title, due, to):
        rows.append({"kind": kind, "title": title, "due": due, "days": (due - day).days, "to": to})

    closed = select(TaskMeta.task_id).where(TaskMeta.status == "cancelled")
    for row in db.scalars(select(StudyTask).where(StudyTask.done.is_(False), StudyTask.due_date.between(first, last), StudyTask.id.not_in(closed))):
        add("Attività", row.title, row.due_date, f"/academic?sezione=activities&attivita={row.id}")
    for row in db.scalars(select(AcademicExam).where(AcademicExam.exam_date.between(first, last), AcademicExam.prep_status != "taken")):
        add("Verifica", row.title, row.exam_date, "/academic?sezione=exams")
    for row in db.scalars(select(PersonalGoal).where(PersonalGoal.active.is_(True), PersonalGoal.due_date.between(first, last))):
        add("Obiettivo", row.title, row.due_date, f"/goals?obiettivo={row.id}")
    for row in db.scalars(select(GoalMilestone).where(GoalMilestone.completed.is_(False), GoalMilestone.due_date.between(first, last))):
        add("Traguardo", row.title, row.due_date, f"/goals?obiettivo={row.goal_id}")
    for row in db.scalars(select(Project).where(Project.status != "completed", Project.target_date.between(first, last))):
        add("Progetto", row.title, row.target_date, f"/projects?id={row.id}")
    # Un documento va rinnovato con anticipo: la finestra è di almeno 30 giorni.
    for row in db.scalars(select(Document).where(Document.status == "ready", Document.expires_on.between(first, day + timedelta(days=max(days, 30))))):
        add("Documento", row.title, row.expires_on, f"/knowledge?vista=documenti&documento={row.id}")
    return sorted(rows, key=lambda row: (row["due"], row["title"]))


def bounds(day: date, tz, days: int = 1) -> tuple[datetime, datetime]:
    return (datetime.combine(day, time.min, tz).astimezone(timezone.utc),
            datetime.combine(day + timedelta(days=days), time.min, tz).astimezone(timezone.utc))


def utc(stamp: datetime) -> datetime:
    return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp


def conflicts(db: Session, day: date, tz, days: int = 2) -> list[dict]:
    start, end = bounds(day, tz, days)
    events = db.scalars(select(PersonalEvent).where(PersonalEvent.starts_at >= start, PersonalEvent.starts_at < end)
                        .order_by(PersonalEvent.starts_at, PersonalEvent.id)).all()
    found, open_until = [], None
    for event in events:
        begun = utc(event.starts_at)
        if open_until and begun < open_until[0]:
            found.append({"first": open_until[1], "second": event.title, "to": f"/calendar?evento={event.id}",
                          "at": begun.astimezone(tz).strftime("%d/%m %H:%M")})
        if event.ends_at and (open_until is None or utc(event.ends_at) > open_until[0]):
            open_until = (utc(event.ends_at), event.title)
    return found


def suggestions(db: Session, day: date, tz) -> list[dict]:
    """Suggerimenti calcolati da regole, non da un modello AI: l'interfaccia lo dichiara."""
    rows = [{"text": f"«{row['first']}» e «{row['second']}» si sovrappongono ({row['at']}).", "to": row["to"]} for row in conflicts(db, day, tz)]
    ranked = priorities(db, day)
    late = [row for row in ranked if row["due"] and row["due"] < day]
    if len(late) >= 3:
        rows.append({"text": f"Hai {len(late)} attività in ritardo. Sposta quelle che non farai oggi.", "to": "/academic?sezione=agenda"})
    week = db.scalars(select(DailyLog).where(DailyLog.day > day - timedelta(days=7), DailyLog.day <= day, DailyLog.sleep_minutes.is_not(None))).all()
    goal = read_targets(db)["sleep_minutes"]
    if len(week) >= MIN_DAYS and (average := sum(row.sleep_minutes for row in week) / len(week)) < goal - 45:
        rows.append({"text": f"Nelle ultime {len(week)} notti registrate hai dormito in media {average / 60:.1f} h, sotto il tuo obiettivo.".replace(".", ",", 1), "to": "/health?vista=benessere"})
    soon = [row for row in deadlines(db, day, 3) if row["kind"] != "Documento"]
    if len(soon) >= 4:
        rows.append({"text": f"Nei prossimi 3 giorni scadono {len(soon)} cose. Conviene anticiparne una oggi.", "to": "/today"})
    return rows[:4]


Zone = Annotated[str, Query(max_length=80)]


@router.get("/home/{day}")
def home(day: date, zone: Zone = "Europe/Rome", db: Session = Depends(get_db)):
    return {"focus": [row for row in priorities(db, day) if not row["blocked"] and row["reasons"]][:5], "deadlines": deadlines(db, day)[:8],
            "suggestions": suggestions(db, day, zone_of(zone)), "targets": read_targets(db)}


def average(values: list) -> float | None:
    return round(sum(values) / len(values), 1) if len(values) >= MIN_DAYS else None


def habit_stats(db: Session, first: date, last: date) -> list[dict]:
    logs: dict[int, dict[date, HabitLog]] = {}
    for log in db.scalars(select(HabitLog).where(HabitLog.day.between(first, last))):
        logs.setdefault(log.habit_id, {})[log.day] = log
    rows = []
    for habit in db.scalars(select(Habit).where(Habit.active.is_(True)).order_by(Habit.id)):
        days, seen = {int(x) for x in habit.days.split(",") if x}, logs.get(habit.id, {})
        planned = [first + timedelta(days=n) for n in range((last - first).days + 1)]
        planned = [d for d in planned if d >= habit.start_date and d.weekday() in days]
        done = sum(d in seen and seen[d].completed for d in planned)
        rows.append({"id": habit.id, "name": habit.name, "planned": len(planned), "done": done,
                     "rate": round(done / len(planned) * 100) if len(planned) >= MIN_DAYS else None})
    return rows


@router.get("/trends")
def trends(end: date, days: int = 7, zone: Zone = "Europe/Rome", db: Session = Depends(get_db)):
    if days not in (7, 30, 90, 365):
        raise HTTPException(422, "Intervallo non valido.")
    try:
        first, before = end - timedelta(days=days - 1), end - timedelta(days=2 * days - 1)
    except OverflowError:
        raise HTTPException(422, "Intervallo non valido.")
    tz = zone_of(zone)
    logs = {row.day: row for row in db.scalars(select(DailyLog).where(DailyLog.day.between(before, end)))}
    completed: dict[date, int] = {}
    for stamp in db.scalars(select(StudyTask.completed_at).where(StudyTask.completed_at >= bounds(before, tz)[0], StudyTask.completed_at < bounds(end, tz)[1])):
        day = utc(stamp).astimezone(tz).date()
        completed[day] = completed.get(day, 0) + 1
    trained = dict(db.execute(select(Workout.day, func.sum(Workout.duration_minutes)).where(Workout.completed.is_(True), Workout.day.between(before, end)).group_by(Workout.day)).all())

    def summary(start: date, stop: date) -> dict:
        rows = [row for day, row in logs.items() if start <= day <= stop]
        pick = lambda name: [getattr(row, name) for row in rows if getattr(row, name) is not None]
        return {"sleep_minutes": average(pick("sleep_minutes")), "sleep_quality": average(pick("sleep_quality")),
                "water": average([row.water for row in rows if row.water]), "steps": average(pick("steps")),
                "move_minutes": average([row.move_minutes for row in rows if row.move_minutes]),
                "weight_grams": average(pick("weight_grams")),
                **{name: average(pick(name)) for name in HEALTH}, "mood": average(pick("mood")), "energy": average(pick("energy")),
                "tasks": sum(count for day, count in completed.items() if start <= day <= stop),
                "workouts": sum(start <= day <= stop for day in trained)}

    series = []
    for n in range(days):
        day = first + timedelta(days=n)
        row = logs.get(day)
        series.append({"day": day, "tasks": completed.get(day, 0), "workout_minutes": trained.get(day, 0),
                       **{name: getattr(row, name) if row else None for name in ("sleep_minutes", "sleep_quality", "steps", "weight_grams", "mood", "energy", *HEALTH)},
                       "water": (row.water or None) if row else None, "move_minutes": (row.move_minutes or None) if row else None,
                       "imported": row.imported if row else []})
    return {"first": first, "end": end, "series": series, "current": summary(first, end), "previous": summary(before, first - timedelta(days=1)),
            "habits": habit_stats(db, first, end), "targets": read_targets(db), "minimum_days": MIN_DAYS}
