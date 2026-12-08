from __future__ import annotations

import os
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

_UTC_ALIASES = {"utc", "gmt", "z", "etc/utc", "etc/gmt"}

_CURATED_TIMEZONES = {
    "system",
    "UTC",
    "Europe/Kyiv",
    "Europe/Berlin",
    "Europe/London",
    "Europe/Paris",
    "Europe/Warsaw",
    "Europe/Prague",
    "Europe/Bucharest",
    "America/New_York",
    "America/Chicago",
    "America/Denver",
    "America/Los_Angeles",
    "America/Sao_Paulo",
    "Asia/Tokyo",
    "Asia/Shanghai",
    "Asia/Singapore",
    "Asia/Dubai",
    "Australia/Sydney",
}


def _system_tzinfo() -> tzinfo:
    return datetime.now().astimezone().tzinfo or timezone.utc


_SYSTEM_TZ: tzinfo = _system_tzinfo()
_display_tz: tzinfo = _SYSTEM_TZ


def system_timezone_name() -> str:
    """Best-effort IANA name of the operating-system timezone."""
    env = os.getenv("TZ", "").strip()
    if env:
        return env
    try:
        text = Path("/etc/timezone").read_text(encoding="utf-8").strip()
        if text:
            return text
    except OSError:
        pass
    try:
        target = os.path.realpath("/etc/localtime")
    except OSError:
        target = ""
    marker = "zoneinfo/"
    if marker in target:
        return target.split(marker, 1)[1]
    return "system"


def resolve_timezone(value: str | None) -> tzinfo:
    name = (value or "").strip()
    if not name or name.casefold() in {"system", "local"}:
        return _SYSTEM_TZ
    if name.casefold() in _UTC_ALIASES:
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return _SYSTEM_TZ


def is_valid_timezone(value: str | None) -> bool:
    name = (value or "").strip()
    if not name or name.casefold() in {"system", "local"}:
        return True
    if name.casefold() in _UTC_ALIASES:
        return True
    try:
        ZoneInfo(name)
        return True
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return False


def timezone_choices() -> list[str]:
    names = set(_CURATED_TIMEZONES)
    try:
        names.update(available_timezones())
    except Exception:
        pass
    return sorted(names, key=lambda value: (value.casefold() != "system", value.casefold()))


def set_display_timezone(value: str | None) -> None:
    """Set the timezone used for UI timestamps and job-log prefixes."""
    global _display_tz
    _display_tz = resolve_timezone(value)


def get_display_timezone() -> tzinfo:
    return _display_tz


def display_timezone_name() -> str:
    name = system_timezone_name()
    return "system" if name == "system" else name


def system_timezone_label() -> str:
    name = system_timezone_name()
    offset = datetime.now(_SYSTEM_TZ).strftime("%z")
    if name == "system":
        return f"системна ({offset})"
    return f"{name} ({offset})"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utcnow().isoformat(timespec="seconds")


def log_timestamp() -> str:
    return datetime.now(_display_tz).strftime("%Y-%m-%d %H:%M:%S %Z")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def format_dt(value: str | None, fallback: str = "—") -> str:
    dt = parse_iso(value)
    if dt is None:
        return fallback
    return dt.astimezone(_display_tz).strftime("%d.%m.%Y %H:%M")


def human_size(value: Any) -> str:
    try:
        size = float(value or 0)
    except (TypeError, ValueError):
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    index = 0
    while size >= 1024 and index < len(units) - 1:
        size /= 1024
        index += 1
    if index == 0:
        return f"{int(size)} {units[index]}"
    return f"{size:.1f} {units[index]}"


def truncate(value: str | None, length: int = 300) -> str:
    text = str(value or "")
    if len(text) <= length:
        return text
    return text[: length - 1].rstrip() + "…"


def parse_int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default
