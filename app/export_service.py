from __future__ import annotations

import imaplib
import re
import traceback
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, ContextManager, Iterable

from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientError

from .config import Settings
from .folders import (
    join_folder,
    normalize_delimiter,
    target_folder_parts,
)
from .mime import flags_for_append
from .repository import Repository
from .security import CredentialCipher, CredentialError
from .storage import Storage, StorageError
from .sync_utils import JobCancelled, friendly_imap_error
from .utils import parse_iso, truncate


SYSTEM_APPEND_FLAGS = {"\\seen", "\\answered", "\\flagged", "\\draft", "\\deleted"}


@dataclass
class ExportStats:
    folders_created: int = 0
    exported: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        return "partial" if self.errors else "success"


ClientFactory = Callable[[dict[str, Any], str, Settings], ContextManager[IMAPClient]]


def parse_append_response(response: Any) -> tuple[int | None, int | None]:
    text = repr(response)
    match = re.search(r"APPENDUID\s+(\d+)\s+(\d+)", text, re.IGNORECASE)
    if not match:
        return None, None
    return int(match.group(2)), int(match.group(1))


def _decode_folder_name(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


class ExportService:
    def __init__(
        self,
        repo: Repository,
        storage: Storage,
        cipher: CredentialCipher,
        settings: Settings,
        client_factory: ClientFactory,
    ):
        self.repo = repo
        self.storage = storage
        self.cipher = cipher
        self.settings = settings
        self.client_factory = client_factory

    def export_messages(
        self,
        source_account_id: int,
        target_account_id: int,
        job_id: str,
        *,
        folder_ids: Iterable[int] | None = None,
        message_ids: Iterable[int] | None = None,
        target_prefix: str = "",
        include_deleted: bool = False,
        force: bool = False,
        only_missing: bool = False,
    ) -> ExportStats:
        stats = ExportStats()
        source = self.repo.get_account(source_account_id)
        target = self.repo.get_account(target_account_id)
        if not source or not target:
            message = "Акаунт-джерело або акаунт-ціль не знайдено"
            self.repo.finish_job(job_id, "error", message, error=message)
            return stats

        is_restore = int(source_account_id) == int(target_account_id)
        action = "Відновлення" if is_restore else "Експорт"
        self.repo.start_job(job_id)
        if is_restore:
            self._log(
                job_id,
                f"Відновлення в той самий акаунт: {source['name']} <{source.get('email', '')}> "
                f"({target['host']}:{target['port']})",
            )
            self._log(
                job_id,
                "Увага: IMAP APPEND створює нові листи (нові UID). "
                "Можливі дублікати, якщо лист уже існує на сервері.",
            )
        else:
            self._log(
                job_id,
                f"Експорт {source['name']} → {target['name']} "
                f"({target['host']}:{target['port']})",
            )
        if only_missing:
            self._log(job_id, "Фільтр: лише листи, яких немає на сервері (remote_deleted).")

        total = self.repo.count_export_messages(
            source_account_id,
            folder_ids=folder_ids,
            message_ids=message_ids,
            only_missing=only_missing,
        )
        self.repo.update_job(job_id, {"progress_total": total})
        if total == 0:
            message = (
                "Немає листів для відновлення (за вибраним фільтром)"
                if is_restore or only_missing
                else "Немає листів для експорту"
            )
            self.repo.finish_job(job_id, "success", message)
            self._log(job_id, message)
            return stats

        self._log(job_id, f"Листів до обробки: {total}")

        try:
            password = self.cipher.decrypt(target["password_enc"])
            with self.client_factory(target, password, self.settings) as client:
                existing_folders, target_delimiter = self._target_folders(client)
                self._log(
                    job_id,
                    f"Цільовий сервер: папок {len(existing_folders)}, "
                    f"роздільник {target_delimiter!r}",
                )

                for index, message in enumerate(
                    self.repo.iter_export_messages(
                        source_account_id,
                        folder_ids=folder_ids,
                        message_ids=message_ids,
                        only_missing=only_missing,
                    ),
                    start=1,
                ):
                    self._check_cancel(job_id)
                    source_parts = message.get("folder_path_parts") or [
                        message.get("folder_remote_name") or "INBOX"
                    ]
                    folder_parts = target_folder_parts(
                        source_parts, target_prefix, target_delimiter
                    )
                    target_folder = join_folder(folder_parts, target_delimiter)
                    progress_text = f"Експорт «{target_folder}»: {index}/{total}"

                    if not force:
                        record = self.repo.get_export_record(
                            int(message["id"]), target_account_id, target_folder
                        )
                        if record and self._export_record_is_valid(
                            client, target_folder, message, record, job_id
                        ):
                            stats.skipped += 1
                            self.repo.advance_job_progress(job_id, 1, progress_text)
                            continue
                        if record:
                            self._log(
                                job_id,
                                f"  Лист #{message['id']}: попередній запис експорту не підтверджено на цільовому сервері; експортуємо повторно",
                            )
                        else:
                            duplicate_uid = self._find_existing_target_uid(
                                client, target_folder, message, job_id
                            )
                            if duplicate_uid is not None:
                                if duplicate_uid >= 0:
                                    self.repo.record_export(
                                        int(message["id"]),
                                        target_account_id,
                                        target_folder,
                                        None if duplicate_uid == 0 else duplicate_uid,
                                        None,
                                        "skip: already exists on target (matched by Message-ID)",
                                    )
                                stats.skipped += 1
                                self._log(
                                    job_id,
                                    f"  Лист #{message['id']}: вже існує у «{target_folder}» (Message-ID збігся або перевірка ненадійна); пропускаю",
                                )
                                self.repo.advance_job_progress(job_id, 1, progress_text)
                                continue

                    try:
                        created = self._ensure_target_folder(
                            client, target_folder, existing_folders, target_delimiter
                        )
                        if created:
                            stats.folders_created += created
                        raw = self.storage.read_message(message["storage_path"])
                        flags = flags_for_append(
                            message.get("flags", []), include_deleted=include_deleted
                        )
                        msg_time = (
                            parse_iso(message.get("internal_date"))
                            or parse_iso(message.get("date_utc"))
                        )
                        response = self._append_message(
                            client, target_folder, raw, flags, msg_time, job_id
                        )
                        target_uid, target_uidvalidity = parse_append_response(response)
                        self.repo.record_export(
                            int(message["id"]),
                            target_account_id,
                            target_folder,
                            target_uid,
                            target_uidvalidity,
                            truncate(repr(response), 1000),
                        )
                        stats.exported += 1
                    except JobCancelled:
                        raise
                    except (StorageError, OSError) as exc:
                        text = f"Лист #{message['id']}: {exc}"
                        stats.errors.append(text)
                        self._log(job_id, f"ПОМИЛКА: {text}")
                    except Exception as exc:
                        text = (
                            f"Лист #{message['id']} «{truncate(message.get('subject'), 80)}»: "
                            f"{friendly_imap_error(exc)}"
                        )
                        stats.errors.append(text)
                        self._log(job_id, f"ПОМИЛКА: {text}")

                    self.repo.advance_job_progress(job_id, 1, progress_text)

            status = stats.status
            message = (
                f"Експортовано {stats.exported}, пропущено {stats.skipped}, "
                f"помилок {len(stats.errors)}, створено папок {stats.folders_created}"
            )
            self.repo.finish_job(job_id, status, message)
            self._log(job_id, message)
            return stats

        except JobCancelled:
            message = "Експорт скасовано користувачем"
            self.repo.finish_job(job_id, "cancelled", message)
            self._log(job_id, message)
            return stats
        except CredentialError as exc:
            message = str(exc)
            self._log(job_id, f"ERROR: {message}")
            self.repo.finish_job(job_id, "error", message, error=message)
            return stats
        except Exception as exc:
            message = friendly_imap_error(exc)
            self._log(job_id, traceback.format_exc())
            self._log(job_id, f"ERROR: {message}")
            self.repo.finish_job(job_id, "error", message, error=message)
            return stats

    def _find_existing_target_uid(
        self,
        client: IMAPClient,
        target_folder: str,
        message: dict[str, Any],
        job_id: str,
    ) -> int | None:
        """Return UID of an already-present message matched by Message-ID.

        Used when there is no local export_map record (common for same-account
        restore). On lookup errors we return None and let normal export proceed
        only when the caller decides it is safe; callers should prefer skipping on
        uncertainty for restore/idempotency-sensitive paths.
        """
        message_id = str(message.get("message_id") or "").strip()
        if not message_id:
            return None
        try:
            if target_folder.upper() != "INBOX" and not client.folder_exists(target_folder):
                return None
            select = client.select_folder(target_folder, readonly=True)
        except Exception as exc:
            self._log(
                job_id,
                f"  Не вдалося перевірити наявність листа у \"{target_folder}\": "
                f"{friendly_imap_error(exc)}; пропускаю для уникнення дубліката",
            )
            return -1
        try:
            found = client.search(["HEADER", "MESSAGE-ID", message_id])
        except Exception:
            try:
                uids = client.search("ALL")
            except Exception as exc:
                self._log(
                    job_id,
                    f"  Не вдалося перевірити Message-ID у \"{target_folder}\": "
                    f"{friendly_imap_error(exc)}; пропускаю для уникнення дубліката",
                )
                return -1
            needle = message_id.casefold().encode("utf-8", errors="ignore")
            for start in range(0, len(uids), 200):
                batch = uids[start : start + 200]
                try:
                    data = client.fetch(batch, ["BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]"])
                except Exception as exc:
                    self._log(
                        job_id,
                        f"  Не вдалося прочитати заголовки у \"{target_folder}\": "
                        f"{friendly_imap_error(exc)}; пропускаю для уникнення дубліката",
                    )
                    return -1
                for uid, item in data.items():
                    raw = item.get(b"BODY[HEADER.FIELDS (MESSAGE-ID)]") or item.get(b"BODY[]") or b""
                    if isinstance(raw, bytes) and needle in raw.casefold():
                        try:
                            return int(uid)
                        except Exception:
                            return 0
            return None
        if not found:
            return None
        try:
            return int(found[0])
        except Exception:
            return 0

    def _export_record_is_valid(
        self,
        client: IMAPClient,
        target_folder: str,
        message: dict[str, Any],
        record: dict[str, Any],
        job_id: str,
    ) -> bool:
        """True only when the previously exported message is still present on target.

        The old behavior trusted local export_map forever. That breaks when the
        target mailbox was cleaned or the message was deleted there: the row
        remained and re-export was skipped. Verify server state before skip.
        """
        target_uid = record.get("target_uid")
        target_uidvalidity = record.get("target_uidvalidity")
        message_id = str(message.get("message_id") or "").strip()

        try:
            if target_folder.upper() != "INBOX" and not client.folder_exists(target_folder):
                return False
            select = client.select_folder(target_folder, readonly=True)
        except Exception as exc:
            self._log(
                job_id,
                "  Не вдалося перевірити папку \""
                + target_folder
                + "\" на цільовому сервері: "
                + friendly_imap_error(exc)
                + "; пропускаю, щоб не створити дублікат (за потреби використайте \"Повторно експортувати\")",
            )
            return True

        current_uidvalidity = select.get(b"UIDVALIDITY")
        if current_uidvalidity is None:
            current_uidvalidity = select.get("UIDVALIDITY")

        if (
            target_uid is not None
            and target_uidvalidity is not None
            and current_uidvalidity is not None
        ):
            try:
                if int(current_uidvalidity) == int(target_uidvalidity):
                    found = client.search(["UID", str(int(target_uid))])
                    if any(int(uid) == int(target_uid) for uid in found):
                        return True
                    # UID known but not found in same UIDVALIDITY namespace.
                    # If no Message-ID to cross-check, treat as absent.
                    if not message_id:
                        return False
            except Exception as exc:
                self._log(
                    job_id,
                    "  Не вдалося перевірити UID "
                    + str(target_uid)
                    + " у \""
                    + target_folder
                    + "\": "
                    + friendly_imap_error(exc)
                    + "; пропускаю, щоб не створити дублікат",
                )
                return True

        if not message_id:
            # No stable identity to confirm absence; avoid duplicates.
            self._log(
                job_id,
                "  Лист #"
                + str(message.get("id"))
                + ": немає UID/Message-ID для перевірки наявності у \""
                + target_folder
                + "\"; пропускаю, щоб не створити дублікат",
            )
            return True

        try:
            found = client.search(["HEADER", "MESSAGE-ID", message_id])
        except Exception:
            # Fallback for servers without HEADER search support.
            try:
                uids = client.search("ALL")
            except Exception as exc:
                self._log(
                    job_id,
                    "  Не вдалося перевірити Message-ID у \""
                    + target_folder
                    + "\": "
                    + friendly_imap_error(exc)
                    + "; пропускаю, щоб не створити дублікат",
                )
                return True
            needle = message_id.casefold().encode("utf-8", errors="ignore")
            for start in range(0, len(uids), 200):
                batch = uids[start : start + 200]
                try:
                    data = client.fetch(batch, ["BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]"])
                except Exception as exc:
                    self._log(
                        job_id,
                        "  Не вдалося прочитати заголовки у \""
                        + target_folder
                        + "\": "
                        + friendly_imap_error(exc)
                        + "; пропускаю, щоб не створити дублікат",
                    )
                    return True
                for item in data.values():
                    raw = item.get(b"BODY[HEADER.FIELDS (MESSAGE-ID)]") or item.get(b"BODY[]") or b""
                    if isinstance(raw, bytes) and needle in raw.casefold():
                        return True
            return False

        return len(found) > 0

    def _target_folders(self, client: IMAPClient) -> tuple[set[str], str | None]:
        folders = client.list_folders()
        names: set[str] = {"INBOX"}
        delimiter: str | None = None
        for _flags, raw_delimiter, raw_name in folders:
            value = normalize_delimiter(raw_delimiter)
            if delimiter is None and value:
                delimiter = value
            name = _decode_folder_name(raw_name)
            names.add(name)
            if name.upper() == "INBOX":
                names.add("INBOX")
        return names, delimiter

    def _ensure_target_folder(
        self,
        client: IMAPClient,
        target_folder: str,
        existing: set[str],
        delimiter: str | None,
    ) -> int:
        if target_folder.upper() == "INBOX" or target_folder in existing:
            return 0
        created = 0
        parts = target_folder.split(delimiter) if delimiter else [target_folder]
        for depth in range(1, len(parts) + 1):
            candidate = delimiter.join(parts[:depth]) if delimiter else parts[0]
            if candidate.upper() == "INBOX" or candidate in existing:
                continue
            try:
                client.create_folder(candidate)
                created += 1
            except Exception:
                if not client.folder_exists(candidate):
                    raise
            existing.add(candidate)
            try:
                client.subscribe_folder(candidate)
            except Exception:
                pass
        return created

    def _append_message(
        self,
        client: IMAPClient,
        target_folder: str,
        raw: bytes,
        flags: list[str],
        msg_time: datetime | None,
        job_id: str,
    ) -> Any:
        try:
            return client.append(target_folder, raw, flags=flags, msg_time=msg_time)
        except (IMAPClientError, imaplib.IMAP4.error):
            # The server rejected the flags (often custom keywords). Retry with
            # only standard flags; do not do this for network errors, because
            # the first APPEND may have succeeded.
            system_flags = [flag for flag in flags if flag.casefold() in SYSTEM_APPEND_FLAGS]
            if system_flags and system_flags != flags:
                self._log(
                    job_id,
                    f"  Сервер не прийняв частину прапорців; повторюю лише з системними: "
                    f"{', '.join(system_flags)}",
                )
                return client.append(target_folder, raw, flags=system_flags, msg_time=msg_time)
            raise

    def _log(self, job_id: str, line: str) -> None:
        self.repo.append_job_log(job_id, line)

    def _check_cancel(self, job_id: str) -> None:
        if self.repo.is_cancel_requested(job_id):
            raise JobCancelled()
