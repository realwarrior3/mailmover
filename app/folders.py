from __future__ import annotations

from typing import Any, Iterable

from .mime import decode_flag

SPECIAL_USE_FLAGS = {
    "\\all": "all",
    "\\archive": "archive",
    "\\drafts": "drafts",
    "\\flagged": "flagged",
    "\\junk": "junk",
    "\\sent": "sent",
    "\\trash": "trash",
}


def clean_folder_flags(flags: Iterable[Any] | None) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw_flag in flags or []:
        flag = decode_flag(raw_flag).strip()
        if not flag:
            continue
        key = flag.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(flag)
    return result


def is_selectable(flags: Iterable[Any]) -> bool:
    keys = {decode_flag(flag).casefold() for flag in flags}
    return "\\noselect" not in keys and "\\nonexistent" not in keys


def special_use(flags: Iterable[Any]) -> str | None:
    for flag in flags:
        value = SPECIAL_USE_FLAGS.get(decode_flag(flag).casefold())
        if value:
            return value
    return None


def folder_parts(remote_name: str, delimiter: str | None) -> list[str]:
    name = remote_name
    if name.upper() == "INBOX":
        return ["INBOX"]
    if delimiter:
        parts = [part for part in name.split(delimiter)]
    else:
        parts = [name]
    return [part for part in parts if part] or [name or "INBOX"]


def normalize_remote_name(remote_name: str) -> str:
    # IMAP treats INBOX case-insensitively, but every other name is exact.
    if remote_name.upper() == "INBOX":
        return "INBOX"
    return remote_name


def normalize_delimiter(delimiter: Any) -> str | None:
    if delimiter is None:
        return None
    if isinstance(delimiter, bytes):
        try:
            delimiter = delimiter.decode("utf-8")
        except UnicodeDecodeError:
            delimiter = delimiter.decode("latin-1", errors="replace")
    value = str(delimiter)
    return value or None


def target_folder_parts(
    source_parts: Iterable[str],
    target_prefix: str = "",
    target_delimiter: str | None = "/",
) -> list[str]:
    source = [part for part in source_parts if part]
    prefix: list[str] = []
    if target_prefix.strip():
        raw_prefix = target_prefix.strip()
        if target_delimiter:
            prefix = [part for part in raw_prefix.split(target_delimiter) if part]
        else:
            prefix = [raw_prefix]
    parts = prefix + source
    if not parts:
        return ["INBOX"]
    if parts[0].upper() == "INBOX":
        parts[0] = "INBOX"
    return parts


def join_folder(parts: Iterable[str], delimiter: str | None) -> str:
    """Join folder parts for the target server.

    When the target advertises no hierarchy delimiter the server is flat, so
    the parts are joined with ``/`` and treated as a single literal folder name
    by :func:`target_folder_parts`/the caller.
    """
    values = [part for part in parts if part]
    if not values:
        return "INBOX"
    return (delimiter or "/").join(values)


def folder_depth(path_parts: Iterable[str]) -> int:
    return max(0, len(list(path_parts)) - 1)
