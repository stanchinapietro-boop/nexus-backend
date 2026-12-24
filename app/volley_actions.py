"""Observed actions use a 200 x 100 court with the home team on the left."""
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import DateTime, ForeignKey, String, Uuid, func, inspect, text
from sqlalchemy.orm import Mapped, Session, mapped_column

from .db import Base
from .life_resources import Workout

ActionSkill = Literal["serve", "receive", "attack", "block", "dig", "set"]


class VolleyAction(Base):
    __tablename__ = "volley_actions"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    workout_id: Mapped[int] = mapped_column(ForeignKey(Workout.id, ondelete="CASCADE"))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    skill: Mapped[str] = mapped_column(String(12))
    outcome: Mapped[str] = mapped_column(String(12))
    player_role: Mapped[str] = mapped_column(String(12))
    x: Mapped[int]
    y: Mapped[int]
    set_number: Mapped[int | None]
    rotation: Mapped[int | None]
    speed_kmh: Mapped[int | None]
    rally: Mapped[str | None] = mapped_column(String(12))


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    id: UUID
    skill: ActionSkill
    outcome: Literal["success", "point", "perfect", "neutral", "error", "blocked"]
    player_role: Literal["setter", "opposite", "middle", "outside", "libero", "other"]
    x: int = Field(strict=True, ge=0, le=199)
    y: int = Field(strict=True, ge=0, le=99)
    set_number: int | None = Field(default=None, strict=True, ge=1, le=99)
    rotation: int | None = Field(default=None, strict=True, ge=1, le=6)
    speed_kmh: int | None = Field(default=None, strict=True, ge=1, le=300)
    rally: Literal["receive_win", "receive_loss", "serve_win", "serve_loss"] | None = None

    @model_validator(mode="after")
    def consistent(self):
        if self.speed_kmh is not None and self.skill != "serve":
            raise ValueError("La velocità è prevista solo in battuta")
        if self.outcome == "perfect" and self.skill != "receive":
            raise ValueError("Solo una ricezione può essere perfetta")
        if self.outcome == "blocked" and self.skill != "attack":
            raise ValueError("Solo un attacco può essere murato")
        if self.rally:
            phase, result = self.rally.split("_")
            if self.skill in ("serve", "receive") and self.skill != phase:
                raise ValueError("Fondamentale incompatibile con la fase dello scambio")
            if (self.outcome == "point" and result == "loss") or (
                self.outcome in ("error", "blocked") and result == "win"
            ):
                raise ValueError("Esito dell'azione incompatibile con il punto")
        return self


def installed(db: Session) -> bool:
    if db.get_bind().dialect.name == "postgresql":
        return bool(db.scalar(text("""
            SELECT has_table_privilege(to_regclass('public.volley_actions'), 'SELECT')
               AND has_table_privilege(to_regclass('public.volley_actions'), 'INSERT')
        """)))
    return inspect(db.connection()).has_table(VolleyAction.__tablename__)
