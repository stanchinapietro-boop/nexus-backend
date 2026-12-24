"""Read-only comparisons for the authenticated NEXUS workspace."""
from datetime import date, datetime, time, timedelta, timezone
from enum import IntEnum
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import Date, case, func, literal, select
from sqlalchemy.orm import Session

from .academic import StudySession
from .db import get_db
from .events import PersonalEvent
from .finance import Account, Transaction
from .projects import Project
from .life_resources import Workout
from .models import Note

router = APIRouter(prefix="/api/analytics", tags=["analytics"])


class Window(IntEnum):
    week = 7
    month = 30
    quarter = 90


class Period(BaseModel):
    start: date
    end: date
    notes: int
    events: int
    study: int
    workouts: int
    transactions: int
    income_cents: int
    expense_cents: int
    projects_due: int
    projects_completed: int


class WorkoutWeek(BaseModel):
    start: date
    end: date
    planned: int = 0
    completed: int = 0


class Comparison(BaseModel):
    current: Period
    previous: Period
    workout_weeks: list[WorkoutWeek]


@router.get("", response_model=Comparison)
def comparison(end: date, days: Window = Window.week, zone: str = Query("UTC", max_length=100),
               db: Session = Depends(get_db)):
    try:
        tz = ZoneInfo(zone)
        after = end + timedelta(days=1)
        middle = after - timedelta(days=days)
        first = middle - timedelta(days=days)
        chart_start = after - timedelta(weeks=5)
        instants = [datetime.combine(day, time.min, tz).astimezone(timezone.utc)
                    for day in (first, middle, after)]
    except (ZoneInfoNotFoundError, ValueError, OverflowError):
        raise HTTPException(422, "Intervallo o fuso orario non valido.")

    def aggregate(metric, column, boundaries, *filters, amount=None):
        start, split, stop = boundaries
        value = func.count() if amount is None else func.sum(amount)
        return (select(literal(metric).label("metric"), func.coalesce(value.filter(column >= split), 0).label("current"),
                       func.coalesce(value.filter(column < split), 0).label("previous"))
                .where(column >= start, column < stop, *filters))

    # Each aggregate reads only its date range. UNION ALL keeps both periods and
    # all modules on one PostgreSQL statement snapshot.
    dates = (first, middle, after)
    query = aggregate("notes", Note.created_at, instants).union_all(
        aggregate("events", PersonalEvent.starts_at, instants),
        aggregate("study", StudySession.ended_at, instants, StudySession.state == "completed"),
        aggregate("workouts", Workout.day, dates, Workout.completed.is_(True)),
        aggregate("transactions", Transaction.day, dates),
        aggregate("income_cents", Transaction.day, dates, Transaction.type == "income", amount=Transaction.amount_cents),
        aggregate("expense_cents", Transaction.day, dates, Transaction.type == "expense", amount=Transaction.amount_cents),
        aggregate("projects_due", Project.target_date, dates),
        aggregate("projects_completed", Project.target_date, dates, Project.status == "completed"),
    )
    rows = {row.metric: row for row in db.execute(query)}
    weeks = [WorkoutWeek(start=chart_start + timedelta(weeks=i),
                         end=chart_start + timedelta(weeks=i + 1, days=-1)) for i in range(5)]
    daily = (select(Workout.day, func.count(), func.count().filter(Workout.completed.is_(True)))
             .where(Workout.day >= chart_start, Workout.day < after).group_by(Workout.day))
    for day, planned, completed in db.execute(daily):
        week = weeks[(day - chart_start).days // 7]
        week.planned += planned
        week.completed += completed
    return Comparison(
        workout_weeks=weeks,
        current=Period(start=middle, end=end, **{key: row.current for key, row in rows.items()}),
        previous=Period(start=first, end=middle - timedelta(days=1),
                        **{key: row.previous for key, row in rows.items()}),
    )

class ChartDays(IntEnum):
    week = 7
    fortnight = 14
    month = 30


class FinanceDays(IntEnum):
    week = 7
    month = 30
    quarter = 90
    year = 365


class DailyFinance(BaseModel):
    day: date
    balance_cents: int
    income_cents: int
    expense_cents: int


@router.get("/finance-daily", response_model=list[DailyFinance])
def finance_days(end: date, days: FinanceDays = FinanceDays.month, db: Session = Depends(get_db)):
    """Closing balances, using the same undated opening amounts as /finance/report."""
    try:
        first = end - timedelta(days=days - 1)
    except OverflowError:
        raise HTTPException(422, "Intervallo non valido.")

    # One statement snapshot. Fold all earlier entries into a single opening bucket.
    bucket = case((Transaction.day >= first, Transaction.day), else_=None).label("bucket")
    daily = (select(bucket,
                    func.sum(Transaction.amount_cents).filter(Transaction.type == "income"),
                    func.sum(Transaction.amount_cents).filter(Transaction.type == "expense"))
             .where(Transaction.day <= end).group_by("bucket"))
    opening = select(literal(None, type_=Date), func.sum(Account.initial_cents), literal(0))
    totals = {}
    balance = None
    for day, incoming, outgoing in db.execute(opening.union_all(daily)):
        if day is None:
            if incoming is not None or outgoing:
                balance = (balance or 0) + (incoming or 0) - (outgoing or 0)
        else:
            totals[day] = (incoming or 0, outgoing or 0)
    if balance is None and not totals:
        return []
    balance = balance or 0
    values = []
    for i in range(days):
        day = first + timedelta(days=i)
        income, expense = totals.get(day, (0, 0))
        balance += income - expense
        values.append(DailyFinance(day=day, balance_cents=balance, income_cents=income, expense_cents=expense))
    return values


class DailyCount(BaseModel):
    day: date
    count: int


@router.get("/daily", response_model=list[DailyCount])
def daily_counts(source: Literal["notes", "events", "projects"], end: date, days: ChartDays = ChartDays.week,
                 zone: str = Query("UTC", max_length=100), db: Session = Depends(get_db)):
    column = {"notes": Note.created_at, "events": PersonalEvent.starts_at, "projects": Project.updated_at}[source]
    try:
        tz = ZoneInfo(zone)
        first = end - timedelta(days=days - 1)
        dates = [first + timedelta(days=i) for i in range(days + 1)]
        boundaries = [datetime.combine(day, time.min, tz).astimezone(timezone.utc) for day in dates]
    except (ValueError, OverflowError, ZoneInfoNotFoundError):
        raise HTTPException(422, "Intervallo o fuso orario non valido.")
    # Group in SQL using local midnights, including 23- and 25-hour days.
    bucket = case(*[(column < stop, i) for i, stop in enumerate(boundaries[1:-1])], else_=days - 1).label("bucket")
    statement = (select(bucket, func.count()).where(column >= boundaries[0], column < boundaries[-1])
                 .group_by("bucket"))
    counts = dict(db.execute(statement).all())
    return [DailyCount(day=day, count=counts.get(i, 0)) for i, day in enumerate(dates[:-1])]
