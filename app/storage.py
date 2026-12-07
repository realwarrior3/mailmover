from __future__ import annotations

import json
import os
import re
import shutil
import unicodedata
import uuid
from pathlib import Path
from typing import Any, Iterable


_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
}


def safe_component(value: str) -> str:
    """Turn one IMAP folder component into a safe, injective directory name.

    Percent-escaping is applied first, so two different IMAP names cannot map
    to the same local directory.  Unicode letters are kept readable.
    """
    original = value or ""
    if original == "":
        return "%00"
    if original == ".":
        return "%2E"
    if original == "..":
        return "%2E%2E"

    normalized = unicodedata.normalize("NFC", original)
    encoded: list[str] = []
    for char in normalized:
        code = ord(char)
        if char == "%":
            encoded.append("%25")
        elif char in {"/", "\\"}:
            encoded.append("%" + format(code, "02X"))
        elif code < 32 or code == 127:
            encoded.append("%" + format(code, "02X"))
        elif char in '<>:"|?*':
            encoded.append("%" + format(code, "02X"))
        else:
            encoded.append(char)
    result = "".join(encoded)

    # Linux allows trailing dots/spaces, but they are unsafe in backups and
    # unusable on Windows.  Encode instead of stripping to keep the mapping
    # injective.
    while result.endswith(".") or result.endswith(" "):
        result = result[:-1] + ("%2E" if result.endswith(".") else "%20")

    if not result:
        result = "%00"
    # Windows reserves device names even with an extension (CON, NUL.txt, ...).
    if result.split(".", 1)[0].upper() in _WINDOWS_RESERVED:
        result = "%" + format(ord(result[0]), "02X") + result[1:]
    if normalized != original:
        import hashlib

        result += "~" + hashlib.sha256(original.encode("utf-8")).hexdigest()[:8]
    if len(result) > 180:
        import hashlib

        digest = hashlib.sha256(original.encode("utf-8")).hexdigest()[:12]
        result = result[:150] + "~" + digest
    return result


class StorageError(RuntimeError):
    pass


class Storage:
    """Raw RFC822 archive with JSON sidecars.

    Layout::

        data/accounts/<id>/mail/<folder>/<local-id>.eml
        data/accounts/<id>/mail/<folder>/<local-id>.json
        data/accounts/<id>/mail/<folder>/.mailmover-folder.json

    The .eml file is the universal, unmodified message.  The .json sidecar
    records the source UID, UIDVALIDITY, flags and dates needed for migration.
    The SQLite database is the fast index over this archive.
    """

    def __init__(self, data_dir: Path | str):
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def account_rel_path(self, account_id: int) -> str:
        return f"accounts/{int(account_id)}"

    def folder_rel_path(self, account_id: int, path_parts: Iterable[str]) -> str:
        parts = [safe_component(part) for part in path_parts if part]
        if not parts:
            parts = ["INBOX"]
        return "/".join([self.account_rel_path(account_id), "mail", *parts])

    def ensure_account(self, account_id: int, name: str = "", email: str = "") -> None:
        root = self.data_dir / self.account_rel_path(account_id)
        root.mkdir(parents=True, exist_ok=True)
        self._write_json(
            root / ".mailmover-account.json",
            {
                "version": 1,
                "account_id": int(account_id),
                "name": name,
                "email": email,
            },
        )

    def resolve(self, relative_path: str | Path) -> Path:
        raw = Path(relative_path)
        candidate = raw if raw.is_absolute() else self.data_dir / raw
        candidate = candidate.resolve()
        try:
            candidate.relative_to(self.data_dir)
        except ValueError as exc:
            raise StorageError("Шлях виходить за межі каталогу даних") from exc
        return candidate

    def _write_json(self, path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name("." + path.name + ".tmp-" + uuid.uuid4().hex)
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, path)

    def write_message(
        self,
        account_id: int,
        path_parts: Iterable[str],
        local_id: str,
        raw: bytes,
        metadata: dict[str, Any],
    ) -> str:
        folder_rel = self.folder_rel_path(account_id, path_parts)
        folder_dir = self.resolve(folder_rel)
        folder_dir.mkdir(parents=True, exist_ok=True)
        eml_path = folder_dir / f"{local_id}.eml"
        json_path = folder_dir / f"{local_id}.json"

        tmp = eml_path.with_name("." + eml_path.name + ".tmp-" + uuid.uuid4().hex)
        with tmp.open("wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, eml_path)

        sidecar = dict(metadata)
        sidecar.setdefault("version", 1)
        sidecar["local_id"] = local_id
        sidecar["eml_file"] = eml_path.name
        self._write_json(json_path, sidecar)
        return f"{folder_rel}/{eml_path.name}"

    def read_message(self, relative_path: str) -> bytes:
        path = self.resolve(relative_path)
        if not path.is_file():
            raise StorageError(f"Файл листа не знайдено: {relative_path}")
        return path.read_bytes()

    def message_path(self, relative_path: str) -> Path:
        path = self.resolve(relative_path)
        if not path.is_file():
            raise StorageError(f"Файл листа не знайдено: {relative_path}")
        return path

    def sidecar_path(self, relative_path: str) -> Path:
        return self.resolve(relative_path).with_suffix(".json")

    def update_message_sidecar(self, relative_path: str, **fields: Any) -> None:
        path = self.sidecar_path(relative_path)
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        data.update(fields)
        data.setdefault("version", 1)
        data["eml_file"] = Path(relative_path).name
        self._write_json(path, data)

    def write_folder_metadata(
        self,
        account_id: int,
        path_parts: Iterable[str],
        metadata: dict[str, Any],
    ) -> None:
        folder_rel = self.folder_rel_path(account_id, path_parts)
        folder_dir = self.resolve(folder_rel)
        folder_dir.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, **metadata}
        self._write_json(folder_dir / ".mailmover-folder.json", payload)

    def delete_message(self, relative_path: str) -> None:
        eml = self.resolve(relative_path)
        if eml.is_file():
            eml.unlink(missing_ok=True)
        sidecar = eml.with_suffix(".json")
        if sidecar.is_file():
            sidecar.unlink(missing_ok=True)

    def delete_account(self, account_id: int) -> None:
        root = self.resolve(self.account_rel_path(account_id))
        if root.exists():
            shutil.rmtree(root)


_FILENAME_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def filename_for_subject(subject: str | None, fallback: str = "message") -> str:
    value = (subject or fallback).strip()
    value = _FILENAME_UNSAFE.sub("_", value)
    value = re.sub(r"\s+", " ", value).strip(" .")
    if not value:
        value = fallback
    if len(value) > 120:
        value = value[:120].rstrip()
    return value + ".eml"
