"""Finite recurring calendar events, materialized for existing clients and reminders."""
import calendar
import hashlib
from datetime import date, datetime, timedelta, timezone
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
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
    occurrences: int | None = Field(default=None, ge=2, le=104)
    until: date | None = None

    @model_validator(mode="after")
    def one_limit(self):
        if (self.until is None) == (self.occurrences is None):
            raise ValueError("Scegli una data finale oppure il numero di eventi.")
        return self


class SeriesInfo(BaseModel):
    frequency: Frequency
    timezone: str
    position: int
    occurrences: int


class EditSnapshot(BaseModel):
    revision: str
    event: EventOut
    timezone: str
    following: int
    total: int


class SeriesEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    scope: Literal["single", "following", "all"]
    event: EventIn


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
def capabilities(details: bool = False, db: Session = Depends(get_db)):
    available = installed(db)
    if details:
        return {"available": available, "edit": available, "until": available}
    return {"available": available}


def _utc(local: datetime) -> datetime:
    """A missing wall time at the spring transition must not silently shift an event."""
    stamp = local.astimezone(timezone.utc)
    if stamp.astimezone(local.tzinfo).replace(tzinfo=None) != local.replace(tzinfo=None):
        raise HTTPException(422, f"L’orario del {local:%d/%m/%Y} non esiste nel fuso della serie. Scegli un altro orario.")
    return stamp


def schedule(data: NewSeries):
    try:
        zone = ZoneInfo(data.timezone)
        anchor = data.event.starts_at.astimezone(zone)
        result = []
        # Inspect one extra occurrence to reject an overlong date range without truncation.
        for i in range(data.occurrences or 105):
            if data.frequency == "monthly":
                year, month = divmod(anchor.year * 12 + anchor.month - 1 + i, 12)
                day = min(anchor.day, calendar.monthrange(year, month + 1)[1])
                local = anchor.replace(year=year, month=month + 1, day=day)
            else:
                local = anchor + timedelta(days=i * (7 if data.frequency == "weekly" else 1))
            if data.until is not None and local.date() > data.until:
                break
            result.append(_utc(local.replace(fold=anchor.fold)))
        if not 2 <= len(result) <= 104:
            raise HTTPException(422, "La data finale deve includere da 2 a 104 eventi.")
        return result
    except (ZoneInfoNotFoundError, ValueError, OverflowError):
        raise HTTPException(422, "Fuso orario o intervallo della serie non valido.") from None


@router.post("", response_model=list[EventOut], status_code=201)
def create_series(data: NewSeries, db: Session = Depends(get_db)):
    if not installed(db):
        raise HTTPException(503, "Ricorrenze non disponibili su questo archivio.")
    starts = schedule(data)
    # Omit the new optional field when replaying a request created by an older client.
    exclude = {"id", "until"} if data.until is None else {"id", "occurrences"}
    fingerprint = hashlib.sha256(data.model_dump_json(exclude=exclude).encode()).hexdigest()
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    created = db.execute(insert(EventSeries).values(id=data.id, fingerprint=fingerprint, frequency=data.frequency,
                         timezone=data.timezone, occurrences=len(starts)).on_conflict_do_nothing(index_elements=["id"]))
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


def _members(db: Session, event_id: int, *, lock: bool = False):
    if not installed(db):
        raise HTTPException(503, "Ricorrenze non disponibili su questo archivio.")
    if lock and db.get_bind().dialect.name == "sqlite":
        # SQLite ignores FOR UPDATE, so serialize edits before reading the snapshot.
        if not db.connection().connection.driver_connection.in_transaction:
            db.execute(text("BEGIN IMMEDIATE"))
    member = db.execute(select(Occurrence.series_id, Occurrence.position, EventSeries.timezone)
                        .join(EventSeries).where(Occurrence.event_id == event_id)).one_or_none()
    if member is None:
        return None, []
    query = (select(Occurrence.position, PersonalEvent)
             .join(PersonalEvent, Occurrence.event_id == PersonalEvent.id)
             .where(Occurrence.series_id == member.series_id).order_by(Occurrence.position))
    if lock:
        # Only life_events is writable by the runtime. Never rewrite the series ledger.
        query = query.with_for_update(of=PersonalEvent)
    rows = db.execute(query).all()
    digest = hashlib.sha256(str(member.series_id).encode())
    selected = None
    for position, row in rows:
        event = EventOut.model_validate(row)
        digest.update(f"{position}:{event.model_dump_json()}\n".encode())
        if row.id == event_id:
            selected = event
    if selected is None:
        return None, []
    snapshot = EditSnapshot(revision=digest.hexdigest(), event=selected, timezone=member.timezone,
                            total=len(rows), following=sum(p >= member.position for p, _ in rows))
    return snapshot, rows


@router.get("/occurrences/{event_id}/edit", response_model=EditSnapshot | None)
def edit_snapshot(event_id: int, db: Session = Depends(get_db)):
    snapshot, _ = _members(db, event_id)
    return snapshot


def _duration(event):
    return event.ends_at - event.starts_at if event.ends_at is not None else None


@router.put("/occurrences/{event_id}", response_model=list[EventOut])
def edit_occurrences(event_id: int, data: SeriesEdit, db: Session = Depends(get_db)):
    snapshot, rows = _members(db, event_id, lock=True)
    if snapshot is None or snapshot.revision != data.revision:
        raise HTTPException(409, "La serie è cambiata. Riapri la modifica per rileggere gli eventi.")
    original, edited = snapshot.event, data.event
    changes = {key: value for key, value in edited.model_dump(exclude={"starts_at", "ends_at"}).items()
               if getattr(original, key) != value}
    targets = {"single": [row for row in rows if row[1].id == event_id],
               "following": rows[-snapshot.following:], "all": rows}[data.scope]
    selected_ids = {row.id for _, row in targets}
    reserved = {EventOut.model_validate(row).starts_at for _, row in rows if row.id not in selected_ids}
    try:
        zone = ZoneInfo(snapshot.timezone)
        # Move by a local wall-clock delta. Each existing exception and month-end date
        # retains its own offset, and unaffected fields stay independent per occurrence.
        local_start = edited.starts_at.astimezone(zone)
        shift = local_start - original.starts_at.astimezone(zone)
        for _, row in targets:
            current = EventOut.model_validate(row)
            start = current.starts_at
            if edited.starts_at != original.starts_at:
                local = start.astimezone(zone)
                start = edited.starts_at if row.id == event_id else _utc((local + shift).replace(fold=local_start.fold))
                if start in reserved:
                    raise HTTPException(422, "Un altro evento della serie inizia già a questo orario.")
            reserved.add(start)
            duration = _duration(edited) if _duration(original) != _duration(edited) else _duration(current)
            row.starts_at = start
            row.ends_at = start + duration if duration is not None else None
            for key, value in changes.items():
                setattr(row, key, value)
    except (ZoneInfoNotFoundError, ValueError, OverflowError):
        raise HTTPException(422, "Fuso orario o intervallo della serie non valido.") from None
    db.commit()
    return [row for _, row in targets]
