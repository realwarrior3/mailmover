from __future__ import annotations

import hashlib
import html
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from typing import Any, Iterable

SYSTEM_FLAGS = {
    "\\seen",
    "\\answered",
    "\\flagged",
    "\\deleted",
    "\\draft",
    "\\recent",
}


@dataclass(frozen=True)
class ParsedMessage:
    sha256: str
    message_id: str | None
    subject: str | None
    from_addr: str | None
    to_addr: str | None
    cc_addr: str | None
    date_utc: str | None
    internal_date: str | None
    size: int


def _clean_header(value: Any) -> str | None:
    if value is None:
        return None
    try:
        text = str(value)
    except Exception:
        return None
    text = re.sub(r"[\r\n]+", " ", text)
    text = re.sub(r"[ \t]+", " ", text).strip()
    return text or None


def _header(msg: Any, name: str) -> str | None:
    try:
        return _clean_header(msg.get(name))
    except Exception:
        return None


def datetime_to_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_header_date(value: str | None) -> str | None:
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if dt is None:
        return None
    return datetime_to_iso(dt)


def parse_internal_date(value: datetime | None) -> str | None:
    if not isinstance(value, datetime):
        return None
    return datetime_to_iso(value)


def parse_message(raw: bytes, internal_date: datetime | None = None) -> ParsedMessage:
    sha256 = hashlib.sha256(raw).hexdigest()
    internal_iso = parse_internal_date(internal_date)
    try:
        msg = BytesParser(policy=policy.default).parsebytes(raw)
    except Exception:
        # A broken message must still be archived; headers are best-effort.
        return ParsedMessage(
            sha256=sha256,
            message_id=None,
            subject=None,
            from_addr=None,
            to_addr=None,
            cc_addr=None,
            date_utc=None,
            internal_date=internal_iso,
            size=len(raw),
        )
    return ParsedMessage(
        sha256=sha256,
        message_id=_header(msg, "Message-ID"),
        subject=_header(msg, "Subject"),
        from_addr=_header(msg, "From"),
        to_addr=_header(msg, "To"),
        cc_addr=_header(msg, "Cc"),
        date_utc=parse_header_date(_header(msg, "Date")),
        internal_date=internal_iso,
        size=len(raw),
    )


def decode_flag(flag: Any) -> str:
    if isinstance(flag, bytes):
        return flag.decode("utf-8", errors="replace")
    return str(flag)


def normalize_flags(flags: Iterable[Any] | None) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw_flag in flags or []:
        flag = decode_flag(raw_flag).strip()
        if not flag:
            continue
        key = flag.casefold()
        if key == "\\recent":
            # \Recent is session state and can never be persisted or exported.
            continue
        if key in seen:
            continue
        seen.add(key)
        result.append(flag)
    return result


def flags_for_append(flags: Iterable[Any] | None, include_deleted: bool = False) -> list[str]:
    result: list[str] = []
    for flag in normalize_flags(flags):
        key = flag.casefold()
        if key == "\\recent":
            continue
        if key == "\\deleted" and not include_deleted:
            continue
        result.append(flag)
    return result


def flags_to_json(flags: Iterable[Any] | None) -> str:
    return json.dumps(normalize_flags(flags), ensure_ascii=False)


def flags_from_json(value: str | None) -> list[str]:
    if not value:
        return []
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return []
    return normalize_flags(data if isinstance(data, list) else [])


def _extract_text_part(part: Any) -> str | None:
    try:
        content = part.get_content()
    except Exception:
        try:
            payload = part.get_payload(decode=True) or b""
            charset = part.get_content_charset() or "utf-8"
            content = payload.decode(charset, errors="replace")
        except Exception:
            return None
    if not isinstance(content, str):
        return None
    return content


def _html_to_text(value: str) -> str:
    value = re.sub(r"(?is)<(script|style|head)\b.*?</\1>", " ", value)
    value = re.sub(r"(?i)<br\s*/?>", "\n", value)
    value = re.sub(r"(?i)</(p|div|tr|li|h[1-6])>", "\n", value)
    value = re.sub(r"(?s)<[^>]+>", " ", value)
    value = html.unescape(value)
    value = re.sub(r"[ \t\f\v]+", " ", value)
    value = re.sub(r"\n[ \t]+", "\n", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip()


def extract_text_preview(raw: bytes, limit: int = 50000) -> str:
    """Return a safe plain-text preview of the message body.

    Attachments are ignored.  HTML-only messages are converted to plain text,
    so the web UI never renders untrusted HTML.
    """
    try:
        msg = BytesParser(policy=policy.default).parsebytes(raw)
    except Exception:
        return ""

    plain_parts: list[str] = []
    html_parts: list[str] = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        if (part.get_content_disposition() or "").lower() == "attachment":
            continue
        content_type = part.get_content_type()
        if content_type == "text/plain":
            text = _extract_text_part(part)
            if text:
                plain_parts.append(text)
        elif content_type == "text/html":
            text = _extract_text_part(part)
            if text:
                html_parts.append(_html_to_text(text))
        if sum(len(x) for x in plain_parts) >= limit:
            break

    text = "\n\n".join(plain_parts) if plain_parts else "\n\n".join(html_parts)
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + "\n\n…"
    return text
