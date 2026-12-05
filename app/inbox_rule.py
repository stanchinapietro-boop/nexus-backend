"""Single-owner routing for newly captured, tagged Inbox records."""
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from .db import get_db

router = APIRouter(prefix="/api/automations/inbox", tags=["automations"])


class InboxStep(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    kind: Literal["tag", "prepend", "append"]
    value: str = Field(min_length=1, max_length=240)

    @model_validator(mode="after")
    def valid_tag(self):
        if self.kind == "tag" and (len(self.value) > 48 or "," in self.value):
            raise ValueError("Il passo tag richiede un solo tag entro 48 caratteri")
        return self


class InboxRule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    enabled: bool = False
    tag: str = Field(default="", max_length=48)
    action: Literal["note", "project", "task"] = "note"
    source: str = Field(default="", max_length=80)
    steps: list[InboxStep] = Field(default_factory=list, max_length=8)
    version: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def require_single_tag(self):
        if (self.enabled and not self.tag) or "," in self.tag:
            raise ValueError("Scegli un singolo tag per attivare la regola")
        return self

    def prepare(self, tags: list[str], title: str, content: str, source: str):
        if not self.enabled or not any(tag.casefold() == self.tag.casefold() for tag in tags):
            return None
        if self.source and self.source.casefold() != source.casefold():
            return None
        labels = list(tags)
        for step in self.steps:
            if step.kind == "tag":
                if all(label.casefold() != step.value.casefold() for label in labels):
                    labels.append(step.value)
            elif step.kind == "prepend":
                content = step.value + ("\n" + content if content else "")
            else:
                content = (content + "\n" if content else "") + step.value
        if len(labels) > 20 or len(content) > 20000:
            return None
        if self.action == "task" and (len(title) > 160 or len(content) > 1000):
            return None
        return labels, content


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
    # Older clients send only the original routing fields.
    current = read_rule(db)
    saved = change.model_copy(update={
        **{key: getattr(current, key) for key in ("source", "steps") if key not in change.model_fields_set},
        "version": change.version+1,
    })
    updated = db.execute(text("""
        UPDATE public.nexus_sync
        SET preferences=jsonb_set(preferences, '{inboxRule}', CAST(:rule AS jsonb)), version=version+1
        WHERE id=1 AND coalesce((preferences->'inboxRule'->>'version')::integer, 0)=:expected
    """), {"rule":saved.model_dump_json(), "expected":change.version})
    if updated.rowcount != 1:
        raise HTTPException(409, "Regola Inbox modificata in un’altra sessione. Ricarica la regola.")
    db.commit()
    return saved
