"""Web Push minimale: cifratura RFC 8291 (aes128gcm) e identità VAPID RFC 8292."""
import base64
import json
import os
import struct
import time
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

# Il server chiama l'indirizzo scelto dal browser: sono ammessi solo i servizi push noti.
HOSTS = ("web.push.apple.com", "fcm.googleapis.com", "updates.push.services.mozilla.com")
SUFFIXES = (".push.apple.com", ".notify.windows.com", ".push.services.mozilla.com")


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def allowed_endpoint(url: str) -> bool:
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        return (parts.scheme == "https" and parts.port in (None, 443) and parts.username is None
                and (host in HOSTS or host.endswith(SUFFIXES)))
    except ValueError:
        return False


def public_bytes(key) -> bytes:
    return key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def new_private_key() -> str:
    return b64(ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value.to_bytes(32, "big"))


def load_private_key(value: str):
    return ec.derive_private_key(int.from_bytes(unb64(value), "big"), ec.SECP256R1())


def _derive(secret: bytes, salt: bytes, info: bytes, length: int) -> bytes:
    return HKDF(hashes.SHA256(), length, salt, info).derive(secret)


def encrypt(payload: bytes, p256dh: str, auth: str, *, key=None, salt: bytes | None = None) -> bytes:
    receiver = unb64(p256dh)
    key = key or ec.generate_private_key(ec.SECP256R1())
    salt = salt or os.urandom(16)
    sender = public_bytes(key.public_key())
    shared = key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), receiver))
    secret = _derive(shared, unb64(auth), b"WebPush: info\0" + receiver + sender, 32)
    content = AESGCM(_derive(secret, salt, b"Content-Encoding: aes128gcm\0", 16))
    nonce = _derive(secret, salt, b"Content-Encoding: nonce\0", 12)
    return salt + struct.pack("!IB", 4096, len(sender)) + sender + content.encrypt(nonce, payload + b"\x02", None)


def contact() -> str:
    """Apple richiede un contatto valido: di norma l'indirizzo pubblico del servizio."""
    chosen = os.getenv("NEXUS_PUSH_CONTACT", "").strip()
    host = os.getenv("VERCEL_PROJECT_PRODUCTION_URL") or os.getenv("VERCEL_URL") or "nexus.example.com"
    return chosen or "https://" + host


def authorization(endpoint: str, private: str) -> str:
    key, parts = load_private_key(private), urlsplit(endpoint)
    claims = {"aud": f"{parts.scheme}://{parts.netloc}", "exp": int(time.time()) + 12 * 3600, "sub": contact()}
    head = ".".join(b64(json.dumps(v, separators=(",", ":")).encode()) for v in ({"typ": "JWT", "alg": "ES256"}, claims))
    r, s = decode_dss_signature(key.sign(head.encode(), ec.ECDSA(hashes.SHA256())))
    token = head + "." + b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={token}, k={b64(public_bytes(key.public_key()))}"


def send(endpoint: str, p256dh: str, auth: str, message: dict, private: str) -> int:
    """Restituisce lo stato HTTP del servizio push, 0 se non è raggiungibile."""
    body = encrypt(json.dumps(message, ensure_ascii=False).encode(), p256dh, auth)
    try:
        return httpx.post(endpoint, content=body, timeout=8, follow_redirects=False, headers={
            "Authorization": authorization(endpoint, private), "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream", "TTL": "14400", "Urgency": "high"}).status_code
    except httpx.HTTPError:
        return 0
