"""Cifratura delle credenziali esterne. La chiave deriva da SESSION_SECRET, che non sta nel database."""
import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException

from .auth import _secret

PREFIX = "enc1:"


def _cipher() -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"nexus-integrations:" + _secret()).digest()))


def seal(value: str) -> str:
    sealed = PREFIX + _cipher().encrypt(value.encode()).decode()
    if len(sealed) > 2000:  # limite della colonna integration_tokens.access_token
        raise HTTPException(400, "Le credenziali sono troppo lunghe.")
    return sealed


def unseal(value: str) -> str:
    if not value.startswith(PREFIX):
        return value  # token TickTick salvati prima della cifratura
    try:
        return _cipher().decrypt(value[len(PREFIX):].encode()).decode()
    except InvalidToken:
        raise HTTPException(424, "Credenziali non più leggibili: scollega e ricollega l’applicazione.")
