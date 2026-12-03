"""Read explicit relationships between application records."""
import re
from typing import Literal
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import String, cast, or_, select
from sqlalchemy.orm import Session

from .academic import StudyTask
from .db import get_db
from .events import PersonalEvent
from .inbox import InboxItem
from .models import Note
from .life_resources import PersonalGoal
from .planner import BlockLink, Placement
from .projects import Project

router = APIRouter(prefix="/api/graph", tags=["graph"])


class Node(BaseModel):
    key: str
    title: str
    kind: str
    path: str


class Connection(BaseModel):
    origin: Node
    destination: Node


class GraphPage(BaseModel):
    connections: list[Connection]
    next_before: int | None


REFERENCE = re.compile(r"\[\[(nota|progetto|attivita|evento|obiettivo):([1-9][0-9]{0,8})\]\]")
DESTINATIONS = {
    "nota": (Note, "Nota", "/knowledge?nota="),
    "evento": (PersonalEvent, "Evento", "/calendar?evento="),
    "obiettivo": (PersonalGoal, "Obiettivo", "/goals?obiettivo="),
    "progetto": (Project, "Progetto", "/projects?id="),
    "attivita": (StudyTask, "Attività", "/academic?sezione=activities&attivita="),
}


def note_connections(db: Session, term: str, before: int | None):
    query = select(Note.id, Note.title, Note.content).where(Note.content.contains("[["))
    if before is not None:
        query = query.where(Note.id < before)
    rows = db.execute(query.order_by(Note.id.desc()).limit(51)).all()
    links = {row.id: set((kind, int(target)) for kind, target in REFERENCE.findall(row.content))
             for row in rows[:50]}
    targets = {}
    for kind, (model, label, path) in DESTINATIONS.items():
        ids = sorted({target for refs in links.values() for key, target in refs if key == kind})
        for offset in range(0, len(ids), 500):
            target_query = select(model.id, model.title).where(model.id.in_(ids[offset:offset+500]))
            for target, title in db.execute(target_query):
                targets[kind, target] = Node(key=f"{kind}-{target}", title=title, kind=label, path=path+str(target))
    edges = []
    for row in rows[:50]:
        origin = Node(key=f"nota-{row.id}", title=row.title, kind="Nota", path=f"/knowledge?nota={row.id}")
        for ref in sorted(links[row.id]):
            target = targets.get(ref)
            if target and target.key != origin.key and term.casefold() in (origin.title+" "+target.title).casefold():
                edges.append(Connection(origin=origin, destination=target))
    return GraphPage(connections=edges, next_before=rows[49].id if len(rows)>50 else None)


def planner_connections(db: Session, relation: str, term: str, before: int | None):
    if relation == "project-goals":
        origin, destination = "progetto", "obiettivo"
        query = (select(Project.id, Project.title, PersonalGoal.id, PersonalGoal.title)
                 .select_from(Placement).join(Project, Placement.key == "project-" + cast(Project.id, String))
                 .join(PersonalGoal, PersonalGoal.id == Placement.goal_id))
    else:
        origin = "evento"
        destination = "attivita" if relation == "task-blocks" else "progetto"
        target = DESTINATIONS[destination][0]
        on_target = (BlockLink.source_key == "school-" + cast(StudyTask.id, String)
                     if relation == "task-blocks" else BlockLink.project_id == Project.id)
        query = (select(PersonalEvent.id, PersonalEvent.title, target.id, target.title)
                 .select_from(BlockLink).join(PersonalEvent, PersonalEvent.id == BlockLink.event_id)
                 .join(target, on_target))
    # Keep the node IDs already exposed by the project-blocks endpoint.
    node_ids = {"evento":"event", "progetto":"project", "attivita":"task", "obiettivo":"goal"}
    source, source_label, source_path = DESTINATIONS[origin]
    target, target_label, target_path = DESTINATIONS[destination]
    if term:
        query = query.where(or_(source.title.icontains(term, autoescape=True),
                                target.title.icontains(term, autoescape=True)))
    if before is not None:
        query = query.where(source.id < before)
    rows = db.execute(query.order_by(source.id.desc()).limit(51)).all()
    return GraphPage(connections=[
        Connection(origin=Node(key=f"{node_ids[origin]}-{sid}", title=source_title, kind=source_label, path=source_path+str(sid)),
                   destination=Node(key=f"{node_ids[destination]}-{tid}", title=target_title, kind=target_label, path=target_path+str(tid)))
        for sid, source_title, tid, target_title in rows[:50]
    ], next_before=rows[49][0] if len(rows) > 50 else None)


@router.get("", response_model=GraphPage)
def graph(q: str = Query("", max_length=100), before: int | None = Query(None, gt=0),
          relation: Literal["inbox", "project-blocks", "task-blocks", "project-goals", "note-links"] = "inbox",
          db: Session = Depends(get_db)):
    if relation == "note-links":
        return note_connections(db, q, before)
    if relation != "inbox":
        return planner_connections(db, relation, q, before)
    targets = (
        (Note, InboxItem.note_id, "Nota", "/knowledge?nota="),
        (Project, InboxItem.project_id, "Progetto", "/projects?id="),
        (PersonalEvent, InboxItem.event_id, "Evento", "/calendar?evento="),
        (StudyTask, InboxItem.task_id, "Attività", "/academic?sezione=activities&attivita="),
    )
    query = select(InboxItem.id, InboxItem.title)
    linked, matches = [], [InboxItem.title.icontains(q, autoescape=True)]
    for model, foreign_key, _, _ in targets:
        query = query.add_columns(model.id, model.title).outerjoin(model, foreign_key == model.id)
        linked.append(model.id.is_not(None))
        matches.append(model.title.icontains(q, autoescape=True))
    query = query.where(or_(*linked))
    if q:
        query = query.where(or_(*matches))
    if before is not None:
        query = query.where(InboxItem.id < before)
    rows = db.execute(query.order_by(InboxItem.id.desc()).limit(51)).all()
    connections = []
    for row in rows[:50]:
        origin = Node(key=f"inbox-{row[0]}", title=row[1], kind="Inbox", path=f"/inbox?id={row[0]}")
        for index, (model, _, kind, path) in enumerate(targets):
            identifier, title = row[2 + 2*index:4 + 2*index]
            if identifier is not None:
                destination = Node(key=f"{model.__tablename__}-{identifier}", title=title, kind=kind,
                                   path=path + str(identifier) if path.endswith("=") else path)
                connections.append(Connection(origin=origin, destination=destination))
    return GraphPage(connections=connections, next_before=rows[49][0] if len(rows) > 50 else None)
