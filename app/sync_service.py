from __future__ import annotations

import traceback
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, ContextManager

from imapclient import IMAPClient

from .config import Settings
from .folders import (
    clean_folder_flags,
    folder_parts,
    is_selectable,
    normalize_delimiter,
    normalize_remote_name,
    special_use,
)
from .mime import normalize_flags, parse_message
from .repository import Repository
from .security import CredentialCipher, CredentialError
from .storage import Storage
from .sync_utils import JobCancelled, get_fetch_value, friendly_imap_error
from .utils import iso_now


@dataclass
class SyncStats:
    folders: int = 0
    messages_new: int = 0
    messages_updated: int = 0
    messages_deleted: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        return "partial" if self.errors else "success"


ClientFactory = Callable[[dict[str, Any], str, Settings], ContextManager[IMAPClient]]


class SyncService:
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

    def sync_account(self, account_id: int, job_id: str) -> SyncStats:
        stats = SyncStats()
        account = self.repo.get_account(account_id)
        if not account:
            self.repo.finish_job(job_id, "error", "Акаунт не знайдено")
            return stats

        self.repo.start_job(job_id)
        self.repo.set_account_status(account_id, "syncing")
        self._log(job_id, f"Початок синхронізації: {account['name']} <{account['email']}>")
        self._log(
            job_id,
            f"Сервер {account['host']}:{account['port']}, режим {account['ssl_mode']}, "
            f"перевірка TLS: {'так' if account['verify_tls'] else 'НІ'}",
        )

        try:
            password = self.cipher.decrypt(account["password_enc"])
            with self.client_factory(account, password, self.settings) as client:
                self._check_cancel(job_id)
                self._log(job_id, "Підключення встановлено")
                folders = self._sync_folders(client, account, job_id)
                stats.folders = sum(1 for f in folders if not f["remote_missing"])

                for index, folder in enumerate(folders, start=1):
                    self._check_cancel(job_id)
                    if not folder["selectable"]:
                        continue
                    self._log(
                        job_id,
                        f"[{index}/{len(folders)}] Папка «{folder['remote_name']}»",
                    )
                    try:
                        folder_stats, processed = self._sync_folder(
                            client, account, folder, job_id
                        )
                        stats.messages_new += folder_stats["new"]
                        stats.messages_updated += folder_stats["updated"]
                        stats.messages_deleted += folder_stats["deleted"]
                    except JobCancelled:
                        raise
                    except Exception as exc:
                        text = friendly_imap_error(exc)
                        stats.errors.append(f"{folder['remote_name']}: {text}")
                        self._log(job_id, f"ПОМИЛКА у папці «{folder['remote_name']}»: {text}")
                        self._log(job_id, traceback.format_exc())
                        if isinstance(exc, (TimeoutError, ConnectionError, EOFError, OSError)):
                            self._log(job_id, "З'єднання з IMAP втрачено; припиняю синхронізацію акаунта.")
                            raise

            status = stats.status
            if not stats.errors:
                message = (
                    f"Готово: папок {stats.folders}, нових листів {stats.messages_new}, "
                    f"оновлено {stats.messages_updated}, "
                    f"позначено зниклими на сервері {stats.messages_deleted}"
                )
            else:
                message = (
                    f"Частково: нових {stats.messages_new}, оновлено {stats.messages_updated}, "
                    f"помилок {len(stats.errors)}"
                )
            self.repo.finish_job(job_id, status, message)
            self.repo.set_account_status(
                account_id,
                "ok" if status == "success" else "partial",
                "\n".join(stats.errors)[:4000] if stats.errors else None,
                touch_sync=True,
            )
            self._log(job_id, message)
            return stats

        except JobCancelled:
            message = "Синхронізацію скасовано користувачем"
            self._log(job_id, message)
            self.repo.finish_job(job_id, "cancelled", message)
            self.repo.set_account_status(account_id, "partial", message, touch_sync=True)
            return stats
        except CredentialError as exc:
            message = str(exc)
            self._fail(job_id, account_id, message)
            return stats
        except Exception as exc:
            message = friendly_imap_error(exc)
            self._log(job_id, traceback.format_exc())
            self._fail(job_id, account_id, message)
            return stats

    def _fail(self, job_id: str, account_id: int, message: str) -> None:
        self._log(job_id, f"ERROR: {message}")
        self.repo.finish_job(job_id, "error", message, error=message)
        self.repo.set_account_status(account_id, "error", message, touch_sync=True)

    def _log(self, job_id: str, line: str) -> None:
        self.repo.append_job_log(job_id, line)

    def _check_cancel(self, job_id: str) -> None:
        if self.repo.is_cancel_requested(job_id):
            raise JobCancelled()

    # ------------------------------------------------------------------
    # Folder discovery
    # ------------------------------------------------------------------
    def _sync_folders(
        self,
        client: IMAPClient,
        account: dict[str, Any],
        job_id: str,
    ) -> list[dict[str, Any]]:
        account_id = int(account["id"])
        raw_folders = client.list_folders()
        entries: dict[str, dict[str, Any]] = {}

        for raw_flags, raw_delimiter, raw_name in raw_folders:
            if isinstance(raw_name, bytes):
                raw_name = raw_name.decode("utf-8", errors="replace")
            name = normalize_remote_name(str(raw_name))
            delimiter = normalize_delimiter(raw_delimiter)
            flags = clean_folder_flags(raw_flags)
            parts = folder_parts(name, delimiter)
            entries[name] = {
                "remote_name": name,
                "name": parts[-1],
                "path_parts": parts,
                "delimiter": delimiter,
                "flags": flags,
                "selectable": is_selectable(flags),
                "special_use": special_use(flags),
                "virtual": False,
            }

        # Some servers omit non-selectable parent folders.  Recreate them so
        # local storage and export can preserve the hierarchy.
        for entry in list(entries.values()):
            delimiter = entry["delimiter"]
            parts = entry["path_parts"]
            if not delimiter:
                continue
            for depth in range(1, len(parts)):
                parent_parts = parts[:depth]
                parent_name = normalize_remote_name(delimiter.join(parent_parts))
                if parent_name in entries:
                    continue
                entries[parent_name] = {
                    "remote_name": parent_name,
                    "name": parent_parts[-1],
                    "path_parts": parent_parts,
                    "delimiter": delimiter,
                    "flags": ["\\Noselect"],
                    "selectable": False,
                    "special_use": None,
                    "virtual": True,
                }

        ordered = sorted(
            entries.values(),
            key=lambda item: (len(item["path_parts"]), item["remote_name"].casefold()),
        )

        parent_ids: dict[str, int] = {}
        seen_names: set[str] = set()
        for entry in ordered:
            delimiter = entry["delimiter"]
            parts = entry["path_parts"]
            parent_name: str | None = None
            if delimiter and len(parts) > 1:
                parent_name = normalize_remote_name(delimiter.join(parts[:-1]))
            parent_id = parent_ids.get(parent_name) if parent_name else None
            storage_path = self.storage.folder_rel_path(account_id, parts)
            folder_id = self.repo.upsert_folder(
                account_id,
                remote_name=entry["remote_name"],
                name=entry["name"],
                path_parts=parts,
                delimiter=delimiter,
                flags=entry["flags"],
                special_use=entry["special_use"],
                selectable=entry["selectable"],
                parent_id=parent_id,
                storage_path=storage_path,
            )
            parent_ids[entry["remote_name"]] = folder_id
            seen_names.add(entry["remote_name"])
            try:
                self.storage.write_folder_metadata(
                    account_id,
                    parts,
                    {
                        "remote_name": entry["remote_name"],
                        "path_parts": parts,
                        "delimiter": delimiter,
                        "flags": entry["flags"],
                        "special_use": entry["special_use"],
                        "selectable": entry["selectable"],
                    },
                )
            except OSError as exc:
                self._log(job_id, f"Не вдалося записати метадані папки: {exc}")

        if raw_folders:
            for existing in self.repo.list_folders(account_id, include_missing=True):
                if existing["remote_name"] not in seen_names:
                    folder_id = int(existing["id"])
                    self.repo.mark_folder_missing(folder_id)
                    marked = self.repo.mark_folder_messages_remote_deleted(folder_id)
                    if marked:
                        self._log(
                            job_id,
                            f"Папка зникла з IMAP: {existing['remote_name']} "
                            f"(локальні копії позначено як видалені на сервері: {marked})",
                        )
        else:
            self._log(
                job_id,
                "Сервер не повернув список папок; пропускаю позначення зниклих папок.",
            )

        self._log(job_id, f"Знайдено папок: {len(ordered)}")
        return self.repo.list_folders(account_id, include_missing=False)

    # ------------------------------------------------------------------
    # Message sync inside one folder
    # ------------------------------------------------------------------
    def _sync_folder(
        self,
        client: IMAPClient,
        account: dict[str, Any],
        folder: dict[str, Any],
        job_id: str,
    ) -> tuple[dict[str, int], int]:
        account_id = int(account["id"])
        folder_id = int(folder["id"])
        remote_name = folder["remote_name"]

        select_response = client.select_folder(remote_name, readonly=True)
        uidvalidity = self._select_int(select_response, "UIDVALIDITY")
        if uidvalidity <= 0:
            uidvalidity = int(folder.get("uidvalidity") or 0)

        remote_uids = sorted(int(uid) for uid in client.search("ALL"))
        self.repo.add_job_total(job_id, len(remote_uids))
        self._log(job_id, f"  UIDVALIDITY={uidvalidity}, листів на сервері: {len(remote_uids)}")

        existing = self.repo.existing_messages_for_folder(folder_id)
        old_uidvalidity = folder.get("uidvalidity")
        changed = (
            old_uidvalidity is not None and int(old_uidvalidity) != uidvalidity
        ) or any(int(row["uidvalidity"]) != uidvalidity for row in existing)
        stats = {"new": 0, "updated": 0, "deleted": 0}
        if changed and existing:
            self._log(
                job_id,
                f"  UIDVALIDITY змінився ({old_uidvalidity} → {uidvalidity}); "
                "виконується зіставлення за вмістом",
            )
            processed = self._reindex_folder(
                client,
                account,
                folder,
                uidvalidity,
                remote_uids,
                existing,
                job_id,
                stats,
            )
        else:
            processed = self._incremental_sync(
                client,
                account,
                folder,
                uidvalidity,
                remote_uids,
                existing,
                job_id,
                stats,
            )

        self.repo.update_folder_sync_state(folder_id, uidvalidity, iso_now())
        self._log(
            job_id,
            f"  Завершено: нових {stats['new']}, оновлено {stats['updated']}, "
            f"зниклих на сервері {stats['deleted']}",
        )
        return stats, processed

    def _incremental_sync(
        self,
        client: IMAPClient,
        account: dict[str, Any],
        folder: dict[str, Any],
        uidvalidity: int,
        remote_uids: list[int],
        existing: list[dict[str, Any]],
        job_id: str,
        stats: dict[str, int],
    ) -> int:
        existing_by_uid = {
            int(row["uid"]): row
            for row in existing
            if int(row["uidvalidity"]) == uidvalidity
        }

        processed = 0
        # 1. Refresh flags/state for all existing remote UIDs.
        remote_set = set(remote_uids)
        for start in range(0, len(remote_uids), self.settings.fetch_batch):
            self._check_cancel(job_id)
            batch = remote_uids[start : start + self.settings.fetch_batch]
            flags_data = self._fetch_with_fallback(client, batch, ["FLAGS"], job_id)
            for uid in batch:
                row = existing_by_uid.get(uid)
                if row is None or uid not in flags_data:
                    continue
                remote_flags = normalize_flags(
                    get_fetch_value(flags_data[uid], "FLAGS") or ()
                )
                changed = remote_flags != row["flags"] or row["remote_deleted"]
                if changed:
                    self.repo.update_message_sync_state(
                        int(row["id"]), flags=remote_flags, remote_deleted=False
                    )
                    self.storage.update_message_sidecar(
                        row["storage_path"],
                        flags=remote_flags,
                        remote_deleted=False,
                    )
                    stats["updated"] += 1
            existing_in_batch = sum(1 for uid in batch if uid in existing_by_uid)
            processed += existing_in_batch
            self._advance_progress(
                job_id, existing_in_batch, f"Синхронізація «{folder['remote_name']}»"
            )

        # 2. Download new messages.
        new_uids = [uid for uid in remote_uids if uid not in existing_by_uid]
        for start in range(0, len(new_uids), self.settings.fetch_batch):
            self._check_cancel(job_id)
            batch = new_uids[start : start + self.settings.fetch_batch]
            fetched = self._fetch_with_fallback(
                client,
                batch,
                ["RFC822", "FLAGS", "INTERNALDATE", "RFC822.SIZE"],
                job_id,
            )
            for uid in batch:
                data = fetched.get(uid)
                if not data:
                    continue
                self._store_new_message(
                    account,
                    folder,
                    uidvalidity,
                    uid,
                    data,
                    job_id,
                )
                stats["new"] += 1
            processed += len(batch)
            self._advance_progress(
                job_id, len(batch), f"Синхронізація «{folder['remote_name']}»"
            )

        # 3. Mark messages that disappeared from the server.
        by_id = {int(row["id"]): row for row in existing}
        missing = [
            message_id
            for uid, row in existing_by_uid.items()
            if uid not in remote_set
            for message_id in [int(row["id"])]
        ]
        for message_id in missing:
            row = by_id.get(message_id)
            if row and not row["remote_deleted"]:
                self.repo.set_message_remote_deleted(message_id, True)
                self.storage.update_message_sidecar(
                    row["storage_path"], remote_deleted=True
                )
                stats["deleted"] += 1
        return processed

    def _reindex_folder(
        self,
        client: IMAPClient,
        account: dict[str, Any],
        folder: dict[str, Any],
        uidvalidity: int,
        remote_uids: list[int],
        existing: list[dict[str, Any]],
        job_id: str,
        stats: dict[str, int],
    ) -> int:
        folder_id = int(folder["id"])
        by_sha: dict[str, list[dict[str, Any]]] = {}
        for row in existing:
            by_sha.setdefault(str(row["sha256"]), []).append(row)
        reused: set[int] = set()
        processed = 0

        for start in range(0, len(remote_uids), self.settings.fetch_batch):
            self._check_cancel(job_id)
            batch = remote_uids[start : start + self.settings.fetch_batch]
            fetched = self._fetch_with_fallback(
                client,
                batch,
                ["RFC822", "FLAGS", "INTERNALDATE", "RFC822.SIZE"],
                job_id,
            )
            for uid in batch:
                data = fetched.get(uid)
                if not data:
                    continue
                raw = get_fetch_value(data, "RFC822")
                if not isinstance(raw, bytes):
                    self._log(job_id, f"  UID {uid}: сервер не повернув тіло листа")
                    continue
                parsed = parse_message(raw, get_fetch_value(data, "INTERNALDATE"))
                candidates = [
                    row
                    for row in by_sha.get(parsed.sha256, [])
                    if int(row["id"]) not in reused
                ]
                if candidates:
                    row = candidates[0]
                    message_id = int(row["id"])
                    reused.add(message_id)
                    flags = normalize_flags(get_fetch_value(data, "FLAGS") or ())
                    self.repo.update_message_from_remote(
                        message_id,
                        {
                            "uid": uid,
                            "uidvalidity": uidvalidity,
                            "message_id": parsed.message_id,
                            "subject": parsed.subject,
                            "from_addr": parsed.from_addr,
                            "to_addr": parsed.to_addr,
                            "cc_addr": parsed.cc_addr,
                            "date_utc": parsed.date_utc,
                            "internal_date": parsed.internal_date,
                            "size": parsed.size,
                            "flags": flags,
                            "remote_deleted": False,
                        },
                    )
                    self.storage.update_message_sidecar(
                        row["storage_path"],
                        uid=uid,
                        uidvalidity=uidvalidity,
                        flags=flags,
                        remote_deleted=False,
                    )
                    stats["updated"] += 1
                else:
                    self._store_new_message(
                        account,
                        folder,
                        uidvalidity,
                        uid,
                        data,
                        job_id,
                        parsed=parsed,
                    )
                    stats["new"] += 1
            processed += len(batch)
            self._advance_progress(
                job_id, len(batch), f"Переіндексація «{folder['remote_name']}»"
            )

        for row in existing:
            message_id = int(row["id"])
            if message_id in reused:
                continue
            if row["remote_deleted"]:
                continue
            self.repo.set_message_remote_deleted(message_id, True)
            self.storage.update_message_sidecar(row["storage_path"], remote_deleted=True)
            stats["deleted"] += 1
        return processed

    def _store_new_message(
        self,
        account: dict[str, Any],
        folder: dict[str, Any],
        uidvalidity: int,
        uid: int,
        data: dict[Any, Any],
        job_id: str,
        parsed: Any | None = None,
    ) -> int:
        raw = get_fetch_value(data, "RFC822")
        if not isinstance(raw, bytes):
            raise RuntimeError(f"UID {uid}: відсутнє тіло листа")
        internal_date = get_fetch_value(data, "INTERNALDATE")
        if parsed is None:
            parsed = parse_message(raw, internal_date)
        flags = normalize_flags(get_fetch_value(data, "FLAGS") or ())
        local_id = uuid.uuid4().hex
        account_id = int(account["id"])
        storage_path = self.storage.write_message(
            account_id,
            folder["path_parts"],
            local_id,
            raw,
            {
                "source": {
                    "account_id": account_id,
                    "folder": folder["remote_name"],
                    "uid": uid,
                    "uidvalidity": uidvalidity,
                },
                "message_id": parsed.message_id,
                "subject": parsed.subject,
                "from": parsed.from_addr,
                "to": parsed.to_addr,
                "cc": parsed.cc_addr,
                "date": parsed.date_utc,
                "internal_date": parsed.internal_date,
                "size": parsed.size,
                "flags": flags,
                "sha256": parsed.sha256,
                "remote_deleted": False,
            },
        )
        try:
            return self.repo.insert_message(
                {
                    "local_id": local_id,
                    "account_id": account_id,
                    "folder_id": int(folder["id"]),
                    "uid": uid,
                    "uidvalidity": uidvalidity,
                    "message_id": parsed.message_id,
                    "subject": parsed.subject,
                    "from_addr": parsed.from_addr,
                    "to_addr": parsed.to_addr,
                    "cc_addr": parsed.cc_addr,
                    "date_utc": parsed.date_utc,
                    "internal_date": parsed.internal_date,
                    "size": parsed.size,
                    "flags": flags,
                    "sha256": parsed.sha256,
                    "storage_path": storage_path,
                }
            )
        except Exception:
            self.storage.delete_message(storage_path)
            raise

    def _fetch_with_fallback(
        self,
        client: IMAPClient,
        uids: list[int],
        fields: list[str],
        job_id: str,
    ) -> dict[int, dict[Any, Any]]:
        if not uids:
            return {}
        try:
            return {
                int(uid): data
                for uid, data in client.fetch(uids, fields).items()
            }
        except Exception as exc:
            conn_problem = isinstance(exc, (TimeoutError, ConnectionError, EOFError, OSError))
            self._log(
                job_id,
                f"  Пакет з {len(uids)} листів не вдалося отримати ({friendly_imap_error(exc)}); "
                + ("зупиняю пакет через проблему зі з'єднанням." if conn_problem else "пробую по одному."),
            )
            if conn_problem:
                raise
        result: dict[int, dict[Any, Any]] = {}
        for uid in uids:
            self._check_cancel(job_id)
            try:
                response = client.fetch([uid], fields)
            except Exception as exc:
                self._log(job_id, f"  UID {uid}: помилка читання: {friendly_imap_error(exc)}")
                if isinstance(exc, (TimeoutError, ConnectionError, EOFError, OSError)):
                    self._log(
                        job_id,
                        "  З'єднання з IMAP нестабільне або перерване; зупиняю спроби для цього пакета.",
                    )
                    raise
                continue
            if response:
                first = next(iter(response.values()))
                result[int(uid)] = first
        return result

    def _advance_progress(self, job_id: str, amount: int, message: str) -> None:
        if amount > 0:
            self.repo.advance_job_progress(job_id, amount, message)

    @staticmethod
    def _select_int(response: dict[Any, Any], key: str) -> int:
        value = get_fetch_value(response, key)
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0
