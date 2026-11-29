"""Single-owner calendar reminders. Dispatch runs in PostgreSQL, independently of HTTP."""
import os
from typing import Literal
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, text
from .events import PersonalEvent
from sqlalchemy.orm import Session

from .db import get_db

router = APIRouter(prefix="/api/automations", tags=["automations"])


NodeKind = Literal["trigger", "condition", "action"]


class FlowNode(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: NodeKind
    x: int = Field(ge=0, le=600)
    y: int = Field(ge=0, le=260)


class Wire(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: NodeKind
    target: NodeKind


class CalendarFlow(BaseModel):
    model_config = ConfigDict(extra="forbid")
    nodes: list[FlowNode] = Field(min_length=2, max_length=3)
    wires: list[Wire] = Field(min_length=1, max_length=2)

    @model_validator(mode="after")
    def connected(self):
        kinds = {n.kind for n in self.nodes}
        expected = ([("trigger", "condition"), ("condition", "action")]
                    if "condition" in kinds else [("trigger", "action")])
        if kinds != {k for pair in expected for k in pair} or len(kinds) != len(self.nodes):
            raise ValueError("Nodi del promemoria non validi")
        if sorted((w.source,w.target) for w in self.wires) != sorted(expected):
            raise ValueError("Collega i nodi dal trigger fino alla notifica")
        return self


class Reminder(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    enabled: bool = False
    lead_minutes: int = Field(default=30, ge=5, le=1440)
    category: str = Field(default="", max_length=30)
    version: int = Field(default=0, ge=0)
    flow: CalendarFlow | None = None

    @model_validator(mode="after")
    def category_requires_condition(self):
        if self.flow and self.category and not any(n.kind=="condition" for n in self.flow.nodes):
            raise ValueError("La categoria richiede un nodo condizione")
        return self


class Run(BaseModel):
    event_id: int
    starts_at: datetime
    status: str
    attempts: int
    checked_at: datetime
    error_code: str | None


class Overview(BaseModel):
    available: bool
    rule: Reminder | None = None
    runs: list[Run] = Field(default_factory=list)


def available(db: Session) -> bool:
    return os.getenv("NEXUS_CALENDAR_REMINDERS") == "1" and db.get_bind().dialect.name == "postgresql"


def read_rule(db: Session) -> Reminder:
    row = db.execute(text("SELECT enabled, lead_minutes, category, version FROM public.nexus_calendar_reminder WHERE id=1")).mappings().one_or_none()
    result = dict(row) if row else {}
    # The diagram belongs to the single-owner rule. The same transaction versions
    # the executable reminder and its diagram without changing the database schema.
    result["flow"] = db.scalar(text("SELECT preferences->'calendarReminderFlow' FROM public.nexus_sync WHERE id=1"))
    return Reminder.model_validate(result)


@router.get("", response_model=Overview)
def overview(db: Session = Depends(get_db)):
    if not available(db):
        return Overview(available=False)
    runs = db.execute(text("""
        SELECT event_id, starts_at, status, attempts, checked_at, error_code
        FROM public.nexus_reminder_runs ORDER BY checked_at DESC, event_id DESC LIMIT 50
    """)).mappings()
    return Overview(available=True, rule=read_rule(db), runs=[Run(**row) for row in runs])


class Match(BaseModel):
    id: int
    title: str
    starts_at: datetime


@router.get("/calendar-reminder/matches", response_model=list[Match])
def preview_matches(lead_minutes: int = Query(ge=5, le=1440), category: str = Query(default="", max_length=30),
                    db: Session = Depends(get_db)):
    now = datetime.now(timezone.utc)
    query = select(PersonalEvent.id, PersonalEvent.title, PersonalEvent.starts_at).where(
        PersonalEvent.starts_at.between(now, now + timedelta(minutes=lead_minutes)))
    if category.strip():
        query = query.where(PersonalEvent.category == category.strip())
    return list(db.execute(query.order_by(PersonalEvent.starts_at, PersonalEvent.id).limit(50)).mappings())


@router.put("/calendar-reminder", response_model=Reminder)
def configure(change: Reminder, db: Session = Depends(get_db)):
    if not available(db):
        raise HTTPException(404, "Automazioni non abilitate in questo ambiente")
    # Serialize first creation and rule changes with the worker, including deactivation.
    db.execute(text("SELECT pg_advisory_xact_lock(16023014, 8)"))
    prior = read_rule(db)
    if change.version != prior.version:
        raise HTTPException(409, "Regola modificata in un’altra sessione. Ricarica prima di salvare.")
    db.execute(text("""
        INSERT INTO public.nexus_calendar_reminder (id, enabled, lead_minutes, category, version)
        VALUES (1, :enabled, :lead_minutes, :category, :version + 1)
        ON CONFLICT (id) DO UPDATE SET enabled=EXCLUDED.enabled, lead_minutes=EXCLUDED.lead_minutes,
            category=EXCLUDED.category, version=EXCLUDED.version
    """), change.model_dump())
    if change.flow:
        db.execute(text("""UPDATE public.nexus_sync SET preferences=jsonb_set(
            preferences, '{calendarReminderFlow}', CAST(:flow AS jsonb)), version=version+1 WHERE id=1"""),
            {"flow":change.flow.model_dump_json()})
    elif prior.flow and change.category and not any(n.kind=="condition" for n in prior.flow.nodes):
        # An older client can still set a category through the original flat API.
        db.execute(text("""UPDATE public.nexus_sync SET preferences=preferences-'calendarReminderFlow',
                        version=version+1 WHERE id=1"""))
    result = read_rule(db)
    db.commit()
    return result
