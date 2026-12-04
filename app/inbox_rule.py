"""Single-owner routing for newly captured, tagged Inbox records."""
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from .db import get_db

router = APIRouter(prefix="/api/automations/inbox", tags=["automations"])


class InboxRule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    enabled: bool = False
    tag: str = Field(default="", max_length=48)
    action: Literal["note", "project", "task"] = "note"
    version: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def require_single_tag(self):
        if (self.enabled and not self.tag) or "," in self.tag:
            raise ValueError("Scegli un singolo tag per attivare la regola")
        return self

    def matches(self, tags: list[str], title: str, content: str) -> bool:
        if not self.enabled or not any(tag.casefold() == self.tag.casefold() for tag in tags):
            return False
        return self.action != "task" or (len(title) <= 160 and len(content) <= 1000)


def available(db: Session) -> bool:
    return db.get_bind().dialect.name == "postgresql" and db.scalar(
        text("SELECT to_regclass('public.nexus_sync') IS NOT NULL"))


def read_rule(db: Session) -> InboxRule:
    value = db.execute(text("SELECT preferences->'inboxRule' FROM public.nexus_sync WHERE id=1")).scalar_one()
    return InboxRule.model_validate(value or {})


@router.get("", response_model=InboxRule | None)
def current_rule(db: Session = Depends(get_db)):
    return read_rule(db) if available(db) else None


@router.put("", response_model=InboxRule)
def save_rule(change: InboxRule, db: Session = Depends(get_db)):
    if not available(db):
        raise HTTPException(503, "Configurazione Inbox indisponibile in questo archivio")
    saved = change.model_copy(update={"version": change.version+1})
    updated = db.execute(text("""
        UPDATE public.nexus_sync
        SET preferences=jsonb_set(preferences, '{inboxRule}', CAST(:rule AS jsonb)), version=version+1
        WHERE id=1 AND coalesce((preferences->'inboxRule'->>'version')::integer, 0)=:expected
    """), {"rule":saved.model_dump_json(), "expected":change.version})
    if updated.rowcount != 1:
        raise HTTPException(409, "Regola Inbox modificata in un’altra sessione. Ricarica la regola.")
    db.commit()
    return saved
