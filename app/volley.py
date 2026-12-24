"""Authenticated, opt-in recording of observed volleyball skills."""
import os
from datetime import date, timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import ForeignKey, String, Uuid, case, func, literal, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from .db import Base, get_db
from .life_resources import Workout
from .volley_actions import Action, ActionSkill, VolleyAction, installed

router = APIRouter(prefix="/api/life/volley", tags=["volley"])
Skill = Literal["serve", "receive", "attack", "block"]


class Sample(Base):
    __tablename__ = "volley_skill_samples"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    workout_id: Mapped[int] = mapped_column(ForeignKey(Workout.id, ondelete="CASCADE"))
    skill: Mapped[str] = mapped_column(String(12))
    attempts: Mapped[int]
    successful: Mapped[int]


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    skill: Skill
    attempts: int = Field(strict=True, ge=1, le=10000)
    successful: int = Field(strict=True, ge=0)

    @model_validator(mode="after")
    def valid_count(self):
        if self.successful > self.attempts:
            raise ValueError("Le riuscite superano i tentativi")
        return self


class Total(BaseModel):
    skill: ActionSkill
    attempts: int
    successful: int


def enabled():
    return os.getenv("NEXUS_VOLLEY_METRICS") == "1"


@router.get("/capabilities")
def capabilities(db: Session = Depends(get_db)):
    if not enabled():
        return {"metrics": False}
    return {"metrics": True, "actions": installed(db)}


def observations(db: Session):
    """Count each observed attempt exactly once across both recording formats."""
    series = select(Sample.workout_id, Sample.skill, Sample.attempts, Sample.successful)
    if installed(db):
        success = VolleyAction.outcome.in_(("success", "point", "perfect"))
        series = series.union_all(select(VolleyAction.workout_id, VolleyAction.skill,
                                         literal(1), case((success, 1), else_=0)))
    return series.subquery().c


class PeriodTotal(Total):
    sessions: int
    current: bool


@router.get("/analysis", response_model=list[PeriodTotal])
def analysis(end: date, days: int = Query(default=30, ge=1, le=365), db: Session = Depends(get_db)):
    if not enabled():
        raise HTTPException(404, "Metriche disattivate")
    if (end - date.min).days < 2 * days - 1:
        raise HTTPException(422, "Intervallo non valido")
    start = end - timedelta(days=days-1)
    current = (Workout.day >= start).label("current")
    samples = observations(db)
    rows = db.execute(select(samples.skill, current, func.count(func.distinct(Workout.id)).label("sessions"),
                             func.sum(samples.attempts).label("attempts"), func.sum(samples.successful).label("successful"))
                      .join(Workout, Workout.id == samples.workout_id)
                      .where(Workout.day.between(start-timedelta(days=days), end),
                             func.lower(func.trim(Workout.sport)).in_(("volley","volleyball","pallavolo","beach volley")))
                      .group_by(samples.skill, current).order_by(samples.skill, current))
    return list(rows.mappings())


def session_workout(workout_id: int, db: Session = Depends(get_db)):
    if not enabled():
        raise HTTPException(404, "Metriche disattivate")
    workout = db.get(Workout, workout_id, with_for_update={"read": True})
    if not workout or workout.sport.strip().lower() not in {"volley", "volleyball", "pallavolo", "beach volley"}:
        raise HTTPException(404, "Allenamento Volley non trovato")
    return workout


@router.get("/{workout_id}/metrics", response_model=list[Total])
def totals(workout: Workout = Depends(session_workout), db: Session = Depends(get_db)):
    samples = observations(db)
    rows = db.execute(select(samples.skill, func.sum(samples.attempts).label("attempts"),
                             func.sum(samples.successful).label("successful"))
                      .where(samples.workout_id == workout.id).group_by(samples.skill).order_by(samples.skill))
    return list(rows.mappings())


@router.post("/{workout_id}/metrics", response_model=list[Total])
def record(data: Observation, workout: Workout = Depends(session_workout), db: Session = Depends(get_db)):
    values = dict(workout_id=workout.id, **data.model_dump())
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    db.execute(insert(Sample).values(**values).on_conflict_do_nothing(index_elements=[Sample.id]))
    stored = db.get(Sample, data.id)
    if not stored or any(getattr(stored, key) != value for key, value in values.items()):
        raise HTTPException(409, "Identificativo già utilizzato per una serie diversa")
    result = totals(workout, db)
    db.commit()
    return result


def actions_workout(workout: Workout = Depends(session_workout), db: Session = Depends(get_db)):
    if not installed(db):
        raise HTTPException(503, "Azioni di campo non disponibili in questo archivio.")
    return workout


@router.get("/{workout_id}/actions", response_model=list[Action])
def actions(workout: Workout = Depends(actions_workout), db: Session = Depends(get_db)):
    return db.scalars(select(VolleyAction).where(VolleyAction.workout_id == workout.id)
                      .order_by(VolleyAction.recorded_at, VolleyAction.id)).all()


@router.post("/{workout_id}/actions", response_model=Action)
def record_action(data: Action, workout: Workout = Depends(actions_workout), db: Session = Depends(get_db)):
    values = dict(workout_id=workout.id, **data.model_dump())
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    db.execute(insert(VolleyAction).values(**values).on_conflict_do_nothing(index_elements=[VolleyAction.id]))
    stored = db.get(VolleyAction, data.id)
    if not stored or any(getattr(stored, key) != value for key, value in values.items()):
        raise HTTPException(409, "Identificativo già utilizzato per un'altra azione")
    db.commit()
    return stored
