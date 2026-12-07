from __future__ import annotations

import imaplib
import socket
import ssl
from typing import Any

from imapclient.exceptions import IMAPClientError, LoginError


class JobCancelled(RuntimeError):
    """Raised by workers when a user requests cancellation."""


def get_fetch_value(data: Any, key: str) -> Any:
    if not data:
        return None
    key_bytes = key.encode("ascii")
    candidates = (
        key_bytes,
        key,
        key.upper().encode("ascii"),
        key.lower().encode("ascii"),
    )
    for candidate in candidates:
        try:
            if candidate in data:
                return data[candidate]
        except TypeError:
            continue
    # imapclient normalises BODY.PEEK[] to BODY[].
    if key.upper().startswith("BODY"):
        for candidate in (b"BODY[]", "BODY[]"):
            try:
                if candidate in data:
                    return data[candidate]
            except TypeError:
                continue
    return None


def friendly_imap_error(exc: BaseException) -> str:
    text = str(exc).strip()
    lowered = text.lower()
    if isinstance(exc, JobCancelled):
        return "Скасовано"
    if isinstance(exc, ssl.SSLCertVerificationError) or "certificate verify failed" in lowered:
        return (
            "Сертифікат сервера не пройшов перевірку (прострочений, самопідписаний "
            "або не збігається ім'я). Для старого сервера увімкніть "
            "«Ігнорувати помилки TLS» в налаштуваннях акаунта."
        )
    if (
        isinstance(exc, LoginError)
        or "authenticationfailed" in lowered
        or ("auth" in lowered and "fail" in lowered)
    ):
        return (
            "Сервер відхилив ім'я користувача або пароль. Перевірте логін і пароль "
            "(для Gmail/Outlook часто потрібен окремий app password)."
        )
    if isinstance(exc, socket.gaierror) or "name or service not known" in lowered:
        return "Не вдалося розпізнати ім'я сервера. Перевірте host або використайте IP-адресу."
    if isinstance(exc, (TimeoutError, socket.timeout)) or "timed out" in lowered:
        return "Сервер не відповів вчасно. Перевірте адресу, порт, фаєрвол або збільште таймаут."
    if isinstance(exc, ConnectionRefusedError) or "connection refused" in lowered:
        return "Сервер відмовив у з'єднанні. Перевірте порт і режим TLS (993/SSL або 143/STARTTLS)."
    if isinstance(exc, ssl.SSLError):
        return f"Помилка TLS: {text or exc.__class__.__name__}"
    if isinstance(exc, (IMAPClientError, imaplib.IMAP4.error)):
        return f"Помилка IMAP: {text or exc.__class__.__name__}"
    return text or exc.__class__.__name__
