"""Pannello personale: diario del giorno, riepilogo delle cose da fare e «svuota la testa»."""
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import JSON, Date, String, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from . import braindump
from .academic import AcademicExam, Course, Lesson, StudyTask, TaskMeta, materialize_recurrences
from .db import Base, get_db
from .events import PersonalEvent
from .life_resources import Habit, HabitLog, PersonalGoal, Workout
from .planner import DayPlan

router = APIRouter(prefix="/api/daily", tags=["daily"])
AREAS = ("corpo", "mente", "lavoro", "soldi", "amore", "famiglia", "svago", "crescita")


class DailyLog(Base):
    __tablename__ = "life_daily"
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    water: Mapped[int] = mapped_column(default=0)
    sleep_minutes: Mapped[int | None]
    move_minutes: Mapped[int] = mapped_column(default=0)
    mood: Mapped[int | None]
    energy: Mapped[int | None]
    line: Mapped[str] = mapped_column(String(280), default="")
    sleep_quality: Mapped[int | None]
    steps: Mapped[int | None]
    weight_grams: Mapped[int | None]
    distance_meters: Mapped[int | None]
    flights: Mapped[int | None]
    heart_rate: Mapped[int | None]  # media del giorno
    heart_min: Mapped[int | None]
    heart_max: Mapped[int | None]
    imported: Mapped[list] = mapped_column(JSON, default=list)  # misure arrivate da Apple Salute


class LifeWheel(Base):
    __tablename__ = "life_wheel"
    year: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    word: Mapped[str] = mapped_column(String(40), default="")
    scores: Mapped[dict] = mapped_column(JSON, default=dict)


class LogPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    water: int = Field(default=0, ge=0, le=30)
    sleep_minutes: int | None = Field(default=None, ge=0, le=1440)
    move_minutes: int = Field(default=0, ge=0, le=1440)
    mood: int | None = Field(default=None, ge=1, le=5)
    energy: int | None = Field(default=None, ge=1, le=5)
    line: str = Field(default="", max_length=280)
    sleep_quality: int | None = Field(default=None, ge=1, le=5)
    steps: int | None = Field(default=None, ge=0, le=200000)
    weight_grams: int | None = Field(default=None, ge=20000, le=400000)
    distance_meters: int | None = Field(default=None, ge=0, le=300000)
    flights: int | None = Field(default=None, ge=0, le=2000)
    heart_rate: int | None = Field(default=None, ge=20, le=250)
    heart_min: int | None = Field(default=None, ge=20, le=250)
    heart_max: int | None = Field(default=None, ge=20, le=250)


class WheelIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    word: str = Field(default="", max_length=40)
    scores: dict[Literal[AREAS], Annotated[int, Field(ge=0, le=10)]] = Field(default_factory=dict)


def zone_of(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise HTTPException(422, "Fuso orario sconosciuto")


def upsert(db, model, keys: dict, values: dict):
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    defaults = {c.name: c.default.arg for c in model.__table__.columns if c.default is not None and c.default.is_scalar}
    db.execute(insert(model).values({**defaults, **keys, **values}).on_conflict_do_update(index_elements=list(keys), set_=values))
    db.commit()


def log_out(row: DailyLog | None, day: date) -> dict:
    fields = LogPatch() if row is None else row
    return {"day": day.isoformat(), **{key: getattr(fields, key) for key in LogPatch.model_fields},
            "imported": row.imported if row else []}


def habit_rows(db: Session, day: date) -> list[dict]:
    habits = db.scalars(select(Habit).where(Habit.active.is_(True), Habit.start_date <= day).order_by(Habit.id)).all()
    done: dict[int, set[date]] = {}
    for habit_id, logged in db.execute(select(HabitLog.habit_id, HabitLog.day).where(
            HabitLog.completed.is_(True), HabitLog.day <= day, HabitLog.day > day - timedelta(days=400))):
        done.setdefault(habit_id, set()).add(logged)
    rows = []
    for habit in habits:
        planned, logged = {int(x) for x in habit.days.split(",") if x}, done.get(habit.id, set())
        if day.weekday() not in planned:
            continue
        cursor, streak = day if day in logged else day - timedelta(days=1), 0
        while cursor >= habit.start_date and cursor > day - timedelta(days=400):
            if cursor.weekday() in planned:
                if cursor not in logged:
                    break
                streak += 1
            cursor -= timedelta(days=1)
        clock = re.match(r"Ore (\d\d:\d\d)", habit.description)
        rows.append({"id": habit.id, "title": habit.name, "kind": habit.kind, "target": habit.target_value, "unit": habit.unit,
                     "time": clock[1] if clock else None, "done": day in logged, "streak": streak,
                     "week": [day - timedelta(days=n) in logged for n in range(6, -1, -1)]})
    return rows


def agenda(db: Session, day: date, tz: ZoneInfo) -> dict:
    """Unica fonte per la pagina Oggi e per la notifica del mattino."""
    materialize_recurrences(db)
    start = datetime.combine(day, time.min, tz).astimezone(timezone.utc)
    end = datetime.combine(day + timedelta(days=1), time.min, tz).astimezone(timezone.utc)
    items = []

    def add(key, kind, title, to, clock=None, end_clock=None, done=False, late=False, detail=""):
        items.append({"key": key, "kind": kind, "title": title, "to": to, "time": clock, "end": end_clock,
                      "done": done, "late": late, "detail": detail})

    def clock(stamp):
        stamp = stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp
        return stamp.astimezone(tz).strftime("%H:%M")

    starts, ends = PersonalEvent.starts_at, PersonalEvent.ends_at
    for row in db.scalars(select(PersonalEvent).where(starts < end, or_(starts >= start, ends > start)).order_by(starts)):
        begun = row.starts_at.replace(tzinfo=timezone.utc) if row.starts_at.tzinfo is None else row.starts_at
        add(f"event-{row.id}", "event", row.title, f"/calendar?evento={row.id}", clock(row.starts_at) if begun >= start else None,
            clock(row.ends_at) if row.ends_at else None, detail=row.location)
    for lesson, course in db.execute(select(Lesson, Course).join(Course, Course.id == Lesson.course_id).where(Lesson.weekday == day.weekday())):
        add(f"lesson-{lesson.id}", "lesson", course.name, "/academic?sezione=timetable", lesson.start_time, lesson.end_time, detail=lesson.room)
    closed = select(TaskMeta.task_id).where(TaskMeta.status == "cancelled")
    for row in db.scalars(select(StudyTask).where(StudyTask.id.not_in(closed), or_(StudyTask.due_date == day,
                          (StudyTask.due_date < day) & StudyTask.done.is_(False))).order_by(StudyTask.due_date, StudyTask.id)):
        add(f"school-{row.id}", "task", row.title, "/academic?sezione=agenda", done=row.done, late=row.due_date < day)
    for row in db.scalars(select(Workout).where(Workout.day == day).order_by(Workout.id)):
        add(f"workout-{row.id}", "workout", row.name, "/health", done=row.completed,
            detail=f"{row.duration_minutes} min" if row.duration_minutes else "")
    for row in db.scalars(select(AcademicExam).where(AcademicExam.exam_date == day, AcademicExam.prep_status != "taken")):
        add(f"exam-{row.id}", "exam", row.title, "/academic?sezione=exams")
    for row in db.scalars(select(PersonalGoal).where(PersonalGoal.due_date == day, PersonalGoal.active.is_(True))):
        add(f"goal-{row.id}", "goal", row.title, f"/goals?obiettivo={row.id}")
    items.sort(key=lambda item: (item["time"] is None, item["time"] or "", not item["late"]))
    undated = db.scalars(select(StudyTask).where(StudyTask.due_date.is_(None), StudyTask.done.is_(False),
                         StudyTask.id.not_in(closed)).order_by(StudyTask.id.desc()).limit(30)).all()
    plan = db.get(DayPlan, day)
    return {"day": day.isoformat(), "items": items, "habits": habit_rows(db, day),
            "list": [{"key": f"school-{row.id}", "title": row.title} for row in undated],
            "priorities": plan.priorities if plan else [], "plan_version": plan.version if plan else 0}


Zone = Annotated[str, Query(max_length=80)]


@router.get("/year/{year}")
def year_view(year: Annotated[int, Field(ge=2000, le=2100)], db: Session = Depends(get_db)):
    rows = db.scalars(select(DailyLog).where(DailyLog.day >= date(year, 1, 1), DailyLog.day <= date(year, 12, 31)).order_by(DailyLog.day))
    wheel = db.get(LifeWheel, year)
    return {"year": year, "days": [log_out(row, row.day) for row in rows], "word": wheel.word if wheel else "",
            "scores": {area: (wheel.scores if wheel else {}).get(area, 5) for area in AREAS}}


@router.put("/year/{year}", status_code=204)
def save_year(year: Annotated[int, Field(ge=2000, le=2100)], body: WheelIn, db: Session = Depends(get_db)):
    upsert(db, LifeWheel, {"year": year}, body.model_dump())


@router.get("/{day}")
def read_day(day: date, zone: Zone = "Europe/Rome", db: Session = Depends(get_db)):
    first = day - timedelta(days=6)
    rows = {row.day: row for row in db.scalars(select(DailyLog).where(DailyLog.day >= first, DailyLog.day <= day))}
    lines = db.scalars(select(DailyLog).where(DailyLog.day < day, DailyLog.line != "").order_by(DailyLog.day.desc()).limit(2))
    return {**agenda(db, day, zone_of(zone)), "log": log_out(rows.get(day), day),
            "week": [log_out(rows.get(first + timedelta(days=n)), first + timedelta(days=n)) for n in range(7)],
            "lines": [{"day": row.day.isoformat(), "line": row.line} for row in lines]}


@router.patch("/{day}")
def write_day(day: date, body: LogPatch, db: Session = Depends(get_db)):
    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(422, "Nessun valore da salvare")
    old = db.get(DailyLog, day)
    if old and old.imported:  # un valore corretto a mano non è più importato
        changes["imported"] = [name for name in old.imported if name not in changes]
    upsert(db, DailyLog, {"day": day}, changes)
    return log_out(db.scalar(select(DailyLog).where(DailyLog.day == day).execution_options(populate_existing=True)), day)


class Dump(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    day: date


Clock = Annotated[str, Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]


class Thought(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: Literal["event", "task", "habit"]
    title: str = Field(min_length=1, max_length=120)
    day: date | None = None
    time: Clock | None = None
    end: Clock | None = None
    days: list[Annotated[int, Field(ge=0, le=6)]] = Field(default_factory=list, max_length=7)

    @model_validator(mode="after")
    def complete(self):
        if self.kind == "event" and not (self.day and self.time):
            raise ValueError("Un impegno richiede giorno e ora")
        if self.kind == "habit" and not self.days:
            raise ValueError("Un’abitudine richiede almeno un giorno")
        return self


class Thoughts(BaseModel):
    items: list[Thought] = Field(min_length=1, max_length=40)
    zone: str = Field(default="Europe/Rome", max_length=80)
    today: date


@router.post("/sort")
def sort_thoughts(body: Dump):
    return braindump.parse(body.text, body.day)


@router.post("/sort/save", status_code=201)
def save_thoughts(body: Thoughts, db: Session = Depends(get_db)):
    tz = zone_of(body.zone)
    for item in body.items:
        if item.kind == "event":
            start = datetime.combine(item.day, time.fromisoformat(item.time), tz)
            stop = datetime.combine(item.day, time.fromisoformat(item.end), tz) if item.end else start + timedelta(hours=1)
            db.add(PersonalEvent(title=item.title, category="personal", starts_at=start.astimezone(timezone.utc),
                                 ends_at=stop.astimezone(timezone.utc), location="", description=""))
        elif item.kind == "habit":
            db.add(Habit(name=item.title, description=f"Ore {item.time}" if item.time else "",
                         days=",".join(map(str, sorted(set(item.days)))), start_date=body.today))
        else:
            task = StudyTask(title=item.title, kind="other", due_date=item.day)
            db.add(task)
            db.flush()
            db.add(TaskMeta(task_id=task.id, important=False, status="todo"))
    db.commit()
    return {"saved": len(body.items)}
