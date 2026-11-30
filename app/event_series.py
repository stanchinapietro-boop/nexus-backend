"""Finite recurring calendar events, materialized for existing clients and reminders."""
import calendar
import hashlib
from datetime import timedelta, timezone
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import ForeignKey, String, UniqueConstraint, Uuid, inspect, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from .db import get_db
from .events import EventIn, EventOut, PersonalEvent
from .projects import CoreBase

router = APIRouter(prefix="/api/life/event-series", tags=["calendar"])
Frequency = Literal["daily", "weekly", "monthly"]


class EventSeries(CoreBase):
    __tablename__ = "life_event_series"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    frequency: Mapped[str] = mapped_column(String(8))
    timezone: Mapped[str] = mapped_column(String(100))
    occurrences: Mapped[int]


class Occurrence(CoreBase):
    __tablename__ = "life_event_occurrences"
    __table_args__ = (UniqueConstraint("series_id", "position"),)
    event_id: Mapped[int] = mapped_column(ForeignKey(PersonalEvent.id, ondelete="CASCADE"), primary_key=True)
    series_id: Mapped[UUID] = mapped_column(ForeignKey(EventSeries.id))
    position: Mapped[int]


class NewSeries(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    event: EventIn
    frequency: Frequency
    timezone: str = Field(min_length=1, max_length=100)
    occurrences: int = Field(ge=2, le=104)


class SeriesInfo(BaseModel):
    frequency: Frequency
    timezone: str
    position: int
    occurrences: int


def installed(db: Session):
    if db.get_bind().dialect.name == "postgresql":
        return db.scalar(text("""
            SELECT coalesce(bool_and(
                coalesce(has_table_privilege(to_regclass(name), 'SELECT'), false)
                AND coalesce(has_table_privilege(to_regclass(name), 'INSERT'), false)
            ), false)
            FROM (VALUES ('public.life_event_series'), ('public.life_event_occurrences')) AS tables(name)
        """))
    catalog = inspect(db.connection())
    return catalog.has_table(EventSeries.__tablename__) and catalog.has_table(Occurrence.__tablename__)


@router.get("/capabilities")
def capabilities(db: Session = Depends(get_db)):
    return {"available": installed(db)}


def schedule(data):
    try:
        zone = ZoneInfo(data.timezone)
        anchor = data.event.starts_at.astimezone(zone)
        result = []
        for i in range(data.occurrences):
            if data.frequency == "monthly":
                year, month = divmod(anchor.year * 12 + anchor.month - 1 + i, 12)
                day = min(anchor.day, calendar.monthrange(year, month + 1)[1])
                local = anchor.replace(year=year, month=month + 1, day=day)
            else:
                local = anchor + timedelta(days=i * (7 if data.frequency == "weekly" else 1))
            result.append(local.replace(fold=anchor.fold).astimezone(timezone.utc))
        return result
    except (ZoneInfoNotFoundError, ValueError, OverflowError):
        raise HTTPException(422, "Fuso orario o intervallo della serie non valido.") from None


@router.post("", response_model=list[EventOut], status_code=201)
def create_series(data: NewSeries, db: Session = Depends(get_db)):
    if not installed(db):
        raise HTTPException(503, "Ricorrenze non disponibili su questo archivio.")
    starts = schedule(data)
    fingerprint = hashlib.sha256(data.model_dump_json(exclude={"id"}).encode()).hexdigest()
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    created = db.execute(insert(EventSeries).values(id=data.id, fingerprint=fingerprint, frequency=data.frequency,
                         timezone=data.timezone, occurrences=data.occurrences).on_conflict_do_nothing(index_elements=["id"]))
    if created.rowcount == 0:
        if db.get(EventSeries, data.id).fingerprint != fingerprint:
            raise HTTPException(409, "Identificativo già usato per una serie diversa.")
        return db.scalars(select(PersonalEvent).join(Occurrence).where(Occurrence.series_id == data.id)
                          .order_by(Occurrence.position)).all()
    duration = data.event.ends_at - data.event.starts_at if data.event.ends_at is not None else None
    fields = data.event.model_dump(exclude={"starts_at", "ends_at"})
    try:
        events = [PersonalEvent(**fields, starts_at=start, ends_at=start+duration if duration is not None else None)
                  for start in starts]
    except OverflowError:
        raise HTTPException(422, "La fine della serie supera l’intervallo supportato.") from None
    db.add_all(events)
    db.flush()
    db.add_all([Occurrence(event_id=row.id, series_id=data.id, position=idx) for idx, row in enumerate(events, 1)])
    db.commit()
    return events


@router.get("/occurrences/{event_id}", response_model=SeriesInfo | None)
def occurrence_info(event_id: int, db: Session = Depends(get_db)):
    if not installed(db):
        return None
    row = db.execute(select(EventSeries.frequency, EventSeries.timezone, Occurrence.position, EventSeries.occurrences)
                     .join(Occurrence).where(Occurrence.event_id == event_id)).mappings().one_or_none()
    return row
