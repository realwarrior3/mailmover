from __future__ import annotations

import base64
import hashlib
import secrets
from typing import Any

from cryptography.fernet import Fernet, InvalidToken


class CredentialError(RuntimeError):
    """Raised when an encrypted credential cannot be decrypted."""


class CredentialCipher:
    """Encrypts account passwords at rest.

    The Fernet key is deterministically derived from ``MAILMOVER_SECRET_KEY``
    (or from the locally generated ``data/secret.key``).  Changing the key
    makes stored account passwords unreadable; the archived mail itself stays
    intact.
    """

    def __init__(self, secret: str):
        if not secret:
            raise ValueError("Secret key must not be empty")
        digest = hashlib.sha256(("mailmover-credential-v1:" + secret).encode("utf-8")).digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(digest))

    def encrypt(self, value: str) -> str:
        return "v1:" + self._fernet.encrypt(value.encode("utf-8")).decode("ascii")

    def decrypt(self, token: str) -> str:
        if not token:
            raise CredentialError("Пароль не збережено")
        if token.startswith("v1:"):
            token = token[3:]
        try:
            return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError, UnicodeError) as exc:
            raise CredentialError(
                "Не вдалося розшифрувати пароль. Перевірте MAILMOVER_SECRET_KEY."
            ) from exc


def verify_admin_password(candidate: str, expected: str) -> bool:
    if not expected:
        return False
    return secrets.compare_digest(
        (candidate or "").encode("utf-8"), expected.encode("utf-8")
    )


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def csrf_matches(expected: str | None, supplied: str | None) -> bool:
    if not expected or not supplied:
        return False
    return secrets.compare_digest(expected.encode("utf-8"), supplied.encode("utf-8"))


def mask_secret(value: Any) -> str:
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= 2:
        return "•" * len(text)
    return "•" * min(12, max(4, len(text) - 2))
