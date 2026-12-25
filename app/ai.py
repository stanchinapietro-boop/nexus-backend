"""Accesso al modello AI, separato dal resto dell'app per poterlo sostituire.

Ordine: chiave salvata dal proprietario, variabili NEXUS_AI_*, identità del progetto Vercel verso AI Gateway.
Tutti parlano il protocollo chat/completions. Le chiavi restano sul server, cifrate, e non tornano mai al browser."""
import base64
import json
import os
import struct
from dataclasses import dataclass

import httpx
from fastapi import HTTPException, Request
from sqlalchemy import String
from sqlalchemy.orm import Mapped, Session, mapped_column

from .db import Base
from .planner import assistant_configuration
from .vault import unseal

GATEWAY = "https://ai-gateway.vercel.sh/v1"
# id: (nome, indirizzo, modello iniziale, modello per la ricerca semantica)
PROVIDERS = {
    "gateway": ("Vercel AI Gateway", GATEWAY, "anthropic/claude-haiku-5.5", "openai/text-embedding-3-small"),
    "openrouter": ("OpenRouter", "https://openrouter.ai/api/v1", "anthropic/claude-haiku-5.5", ""),
    "openai": ("OpenAI", "https://api.openai.com/v1", "", "text-embedding-3-small"),
}
DIMENSIONS = 256


class AiSettings(Base):
    __tablename__ = "life_ai_settings"
    id: Mapped[int] = mapped_column(primary_key=True)
    consent: Mapped[bool] = mapped_column(default=False)
    provider: Mapped[str] = mapped_column(String(20), default="")
    model: Mapped[str] = mapped_column(String(100), default="")
    token: Mapped[str | None] = mapped_column(String(2000))


@dataclass(frozen=True)
class Provider:
    name: str
    url: str
    model: str
    token: str
    embedding: str = ""


def provider(db: Session, request: Request) -> Provider | None:
    row = db.get(AiSettings, 1)
    if row and row.token and row.provider in PROVIDERS:
        name, url, model, embedding = PROVIDERS[row.provider]
        if row.model or model:
            return Provider(name, url, row.model or model, unseal(row.token), embedding)
    url, model = assistant_configuration()
    if url and model:
        return Provider("Provider del server", url, model, os.getenv("NEXUS_AI_TOKEN", ""), os.getenv("NEXUS_AI_EMBEDDING", ""))
    identity = request.headers.get("x-vercel-oidc-token", "") if os.getenv("VERCEL") else ""
    if identity:
        name, url, model, embedding = PROVIDERS["gateway"]
        return Provider(name, url, (row.model if row and not row.token else "") or model, identity, embedding)
    return None


def consented(db: Session) -> bool:
    row = db.get(AiSettings, 1)
    return bool(row and row.consent)


def _post(config: Provider, path: str, body: dict, timeout: float) -> dict:
    headers = {"Authorization": "Bearer " + config.token} if config.token else {}
    try:
        response = httpx.post(config.url + path, json=body, headers=headers, timeout=timeout, follow_redirects=False)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as error:
        code = error.response.status_code
        if code in (401, 403):
            raise HTTPException(424, f"{config.name} non autorizza la richiesta. Controlla chiave e fatturazione del provider.") from None
        if code == 402:
            raise HTTPException(424, f"{config.name}: credito esaurito o non attivo.") from None
        if code == 429:
            raise HTTPException(429, f"{config.name} ha raggiunto il limite di richieste. Riprova tra poco.") from None
        raise HTTPException(502, f"{config.name} ha risposto con un errore ({code}).") from None
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, f"{config.name} non è raggiungibile. Riprova.") from None


def chat(config: Provider, messages: list[dict], tools: list[dict] | None = None, limit: int = 4000) -> dict:
    """Restituisce il messaggio del modello così com'è: con gli strumenti va rimandato invariato."""
    body = {"model": config.model, "messages": messages, "max_tokens": limit, "stream": False}
    if tools:
        body["tools"] = tools
    try:
        choice = _post(config, "/chat/completions", body, 75)["choices"][0]
        reply = choice["message"]
        if not isinstance(reply, dict) or not (reply.get("content") or reply.get("tool_calls")):
            raise ValueError()
        if reply.get("tool_calls") and choice.get("finish_reason") == "length":
            raise ValueError()  # argomenti troncati: non vanno eseguiti
        return reply
    except (KeyError, IndexError, TypeError, ValueError):
        raise HTTPException(502, "Il modello non ha restituito una risposta utilizzabile.") from None


def text_of(reply: dict) -> str:
    content = reply.get("content") or ""
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return content.strip()


def object_of(reply: dict) -> dict:
    text = text_of(reply)
    try:
        found = json.loads(text[text.index("{"):text.rindex("}") + 1])
        return found if isinstance(found, dict) else {}
    except ValueError:
        return {}


def embed(config: Provider | None, texts: list[str]) -> list[list[float]] | None:
    """None quando il provider non offre la ricerca semantica: resta quella per parole."""
    if config is None or not config.embedding or not texts:
        return None
    vectors = []
    try:
        for start in range(0, len(texts), 64):
            data = _post(config, "/embeddings", {"model": config.embedding, "input": texts[start:start + 64], "dimensions": DIMENSIONS}, 40)["data"]
            vectors += [row["embedding"] for row in sorted(data, key=lambda row: row["index"])]
    except (HTTPException, KeyError, TypeError):
        return None
    return vectors if len(vectors) == len(texts) and all(len(vector) == DIMENSIONS for vector in vectors) else None


def pack(vector: list[float]) -> str:
    return base64.b64encode(struct.pack(f"<{DIMENSIONS}f", *vector)).decode()


def similarity(packed: str, vector: list[float]) -> float:
    stored = struct.unpack(f"<{DIMENSIONS}f", base64.b64decode(packed))
    size = (sum(x * x for x in stored) * sum(x * x for x in vector)) ** 0.5
    return sum(a * b for a, b in zip(stored, vector)) / size if size else 0.0
