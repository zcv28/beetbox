"""Notifications to browsers and the installed app (web push), without a library for it.

Each message is encrypted for the one browser it goes to (RFC 8291) and signed with this
server's own key (VAPID, RFC 8292); the browser maker's push service passes it on without
being able to read it. The key is made on first use and kept in the data folder.
"""

from __future__ import annotations

import base64
import json
import os
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

CURVE = ec.SECP256R1()
KEEP = 86400  # how long the push service holds on to a message for a browser that is off
# Who runs the sender, which push services ask for: the project's page, as in USER_AGENT.
CONTACT = "https://github.com/zcv28/beetbox"
MAX_BYTES = 3000  # a push service takes 4096 with everything around it


class Gone(RuntimeError):
    """The browser no longer wants messages (turned off there, or uninstalled)."""


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _point(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )


def _hkdf(salt: bytes, info: bytes, length: int, secret: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(secret)


def encrypt(
    text: bytes,
    p256dh: str,
    auth: str,
    key: ec.EllipticCurvePrivateKey | None = None,
    salt: bytes | None = None,
) -> bytes:
    """``text`` for the browser with these keys (``key`` and ``salt`` are for the tests)."""
    theirs = unb64(p256dh)
    key, salt = key or ec.generate_private_key(CURVE), salt or os.urandom(16)
    ours = _point(key.public_key())
    shared = key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(CURVE, theirs))
    secret = _hkdf(unb64(auth), b"WebPush: info\0" + theirs + ours, 32, shared)
    aes = AESGCM(_hkdf(salt, b"Content-Encoding: aes128gcm\0", 16, secret))
    nonce = _hkdf(salt, b"Content-Encoding: nonce\0", 12, secret)
    head = salt + (4096).to_bytes(4, "big") + bytes([len(ours)]) + ours
    return head + aes.encrypt(nonce, text + b"\x02", None)


class Keys:
    """This server's signing key."""

    def __init__(self, path: Path):
        self.path = path
        self._key: ec.EllipticCurvePrivateKey | None = None

    @property
    def key(self) -> ec.EllipticCurvePrivateKey:
        if self._key is None:
            if self.path.exists():
                self._key = serialization.load_pem_private_key(self.path.read_bytes(), None)  # type: ignore[assignment]
            else:
                key = ec.generate_private_key(CURVE)
                pem = key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
                # Readable by its owner from the start.
                with os.fdopen(os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600), "wb") as f:
                    f.write(pem)
                self._key = key
        return self._key  # type: ignore[return-value]

    @property
    def public(self) -> str:
        """What a browser needs to subscribe."""
        return b64(_point(self.key.public_key()))

    def header(self, endpoint: str) -> str:
        parts = urlsplit(endpoint)
        claims = {
            "aud": f"{parts.scheme}://{parts.netloc}",
            "exp": int(time.time()) + 12 * 3600,
            "sub": CONTACT,
        }
        signed = ".".join(
            b64(json.dumps(x, separators=(",", ":")).encode())
            for x in ({"typ": "JWT", "alg": "ES256"}, claims)
        )
        r, s = decode_dss_signature(self.key.sign(signed.encode(), ec.ECDSA(hashes.SHA256())))
        token = f"{signed}.{b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"
        return f"vapid t={token}, k={self.public}"


def valid(sub: Any) -> bool:
    """Is this a subscription as a browser gives it?"""
    try:
        url = urlsplit(sub["endpoint"])
        point = unb64(sub["keys"]["p256dh"])
        ec.EllipticCurvePublicKey.from_encoded_point(CURVE, point)
        return url.scheme == "https" and bool(url.netloc) and len(unb64(sub["keys"]["auth"])) == 16
    except (KeyError, TypeError, ValueError):
        return False


def _payload(message: dict[str, str]) -> bytes:
    body = message.get("body", "")
    while True:
        data = json.dumps({**message, "body": body}, ensure_ascii=False).encode()
        if len(data) <= MAX_BYTES or not body:
            return data
        body = body[: len(body) * 3 // 4].rstrip() + "…" if len(body) > 8 else ""


def send(http: httpx.Client, keys: Keys, sub: dict[str, Any], message: dict[str, str]) -> None:
    r = http.post(
        sub["endpoint"],
        content=encrypt(_payload(message), sub["keys"]["p256dh"], sub["keys"]["auth"]),
        headers={
            "Authorization": keys.header(sub["endpoint"]),
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(KEEP),
        },
    )
    if r.status_code in (404, 410):
        raise Gone("the browser turned notifications off")
    r.raise_for_status()
