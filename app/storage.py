"""File privati. In cloud il bucket Supabase è raggiungibile solo con link firmati di breve durata.

La chiave amministrativa di Supabase resta dentro la Edge Function `nexus-storage`: questo server si presenta
con una propria chiave casuale, di cui il database conserva la copia cifrata e l'impronta."""
import hashlib
import os
import re
import secrets
from pathlib import Path

import httpx
from fastapi import HTTPException
from sqlalchemy import String
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from .db import Base
from .vault import seal, unseal

MAX_BYTES = 25 * 1024 * 1024
PATH = re.compile(r"[a-f0-9]{32}")


class StorageKey(Base):
    __tablename__ = "life_storage_key"
    id: Mapped[int] = mapped_column(primary_key=True)
    sealed: Mapped[str] = mapped_column(String(2000))
    digest: Mapped[str] = mapped_column(String(64))


def endpoint() -> str:
    return os.getenv("NEXUS_STORAGE_URL", "").rstrip("/")


def local_directory() -> Path:
    return Path(os.getenv("NEXUS_FILES_DIR") or "files")


def available() -> bool:
    return bool(endpoint()) or not os.getenv("VERCEL")


def _key(db: Session) -> str:
    row = db.get(StorageKey, 1)
    if row is None:
        token = secrets.token_urlsafe(32)
        db.execute(pg_insert(StorageKey).values(id=1, sealed=seal(token), digest=hashlib.sha256(token.encode()).hexdigest())
                   .on_conflict_do_nothing(index_elements=["id"]))
        db.commit()
        row = db.get(StorageKey, 1, populate_existing=True)
    return unseal(row.sealed)


def _ask(db: Session, operation: str, path: str) -> dict:
    if not available():
        raise HTTPException(503, "Archivio documenti da configurare sul server.")
    key = _key(db)
    db.commit()  # nessuna connessione al database aperta durante l'attesa
    try:
        response = httpx.post(endpoint(), json={"operation": operation, "path": path}, headers={"x-nexus-key": key}, timeout=20)
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, "Archivio documenti non raggiungibile. Riprova.") from None


def _file(path: str) -> Path:
    if not PATH.fullmatch(path):
        raise HTTPException(404, "File non trovato")
    return local_directory() / path


def upload_url(db: Session, path: str, document_id: int) -> str:
    return _ask(db, "upload", path)["url"] if endpoint() else f"/api/documents/{document_id}/content"


def download_url(db: Session, path: str, document_id: int) -> str:
    return _ask(db, "download", path)["url"] if endpoint() else f"/api/documents/{document_id}/content"


def read(db: Session, path: str) -> bytes:
    if not endpoint():
        file = _file(path)
        if not file.is_file():
            raise HTTPException(409, "Il file non è ancora arrivato. Ripeti il caricamento.")
        return file.read_bytes()
    url = _ask(db, "download", path)["url"]
    data = bytearray()
    try:
        with httpx.stream("GET", url, timeout=60) as response:
            if response.status_code in (400, 404):
                raise HTTPException(409, "Il file non è ancora arrivato. Ripeti il caricamento.")
            response.raise_for_status()
            for part in response.iter_bytes():
                data += part
                if len(data) > MAX_BYTES:
                    raise HTTPException(413, "Il file supera 25 MB.")
    except httpx.HTTPError:
        raise HTTPException(502, "Archivio documenti non raggiungibile. Riprova.") from None
    return bytes(data)


def write_local(path: str, data: bytes) -> None:
    local_directory().mkdir(parents=True, exist_ok=True)
    _file(path).write_bytes(data)


def remove(db: Session, path: str) -> None:
    if endpoint():
        _ask(db, "remove", path)
    else:
        _file(path).unlink(missing_ok=True)
