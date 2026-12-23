from __future__ import annotations

import json
import uuid
from typing import Any, Iterable, Iterator

from .db import Database
from .utils import iso_now, log_timestamp

DEFAULT_SETTINGS = {
    "timezone": "system",
    "auto_purge_days": "30",
    "job_log_retention_days": "30",
    "last_vacuum_at": "",
}
SETTINGS_KEYS = {"timezone", "auto_purge_days", "job_log_retention_days", "last_vacuum_at"}


def _json_list(value: str | None) -> list[Any]:
    if not value:
        return []
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _like_contains(value: str) -> str:
    """Build a case-insensitive ``LIKE`` pattern with user input escaped.

    ``%``, ``_`` and the escape character itself must not be interpreted as
    wildcards, otherwise a search for ``100%`` or ``a_b`` would match far more
    than intended.
    """
    escaped = (
        value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )
    return f"%{escaped}%"


class Repository:
    def __init__(self, db: Database):
        self.db = db

    # ------------------------------------------------------------------
    # Accounts
    # ------------------------------------------------------------------
    def list_accounts(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT a.*,
                       (SELECT COUNT(*) FROM folders f
                         WHERE f.account_id = a.id AND f.remote_missing = 0) AS folder_count,
                       (SELECT COUNT(*) FROM messages m
                         WHERE m.account_id = a.id) AS message_count,
                       (SELECT COALESCE(SUM(m.size), 0) FROM messages m
                         WHERE m.account_id = a.id) AS total_size
                  FROM accounts a
                 ORDER BY lower(a.name), a.id
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def get_account(self, account_id: int) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        return dict(row) if row else None

    def find_account_by_email(self, email: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM accounts WHERE lower(email) = lower(?) ORDER BY id LIMIT 1",
                (email,),
            ).fetchone()
        return dict(row) if row else None

    def create_account(self, values: dict[str, Any]) -> int:
        now = iso_now()
        fields = {
            "name": values["name"],
            "email": values.get("email", ""),
            "host": values["host"],
            "port": int(values.get("port", 993)),
            "username": values["username"],
            "password_enc": values["password_enc"],
            "ssl_mode": values.get("ssl_mode", "ssl"),
            "verify_tls": int(bool(values.get("verify_tls", True))),
            "allow_legacy_tls": int(bool(values.get("allow_legacy_tls", False))),
            "sync_enabled": int(bool(values.get("sync_enabled", True))),
            "sync_interval_minutes": int(values.get("sync_interval_minutes", 0)),
            "notes": values.get("notes", ""),
            "status": "new",
            "created_at": now,
            "updated_at": now,
        }
        columns = ", ".join(fields)
        placeholders = ", ".join("?" for _ in fields)
        with self.db.connect() as conn:
            cursor = conn.execute(
                f"INSERT INTO accounts ({columns}) VALUES ({placeholders})",
                tuple(fields.values()),
            )
            return int(cursor.lastrowid)

    def update_account(self, account_id: int, values: dict[str, Any]) -> None:
        allowed = {
            "name",
            "email",
            "host",
            "port",
            "username",
            "password_enc",
            "ssl_mode",
            "verify_tls",
            "allow_legacy_tls",
            "sync_enabled",
            "sync_interval_minutes",
            "notes",
        }
        fields: dict[str, Any] = {}
        for key, value in values.items():
            if key not in allowed:
                continue
            if key in {"verify_tls", "allow_legacy_tls", "sync_enabled"}:
                value = int(bool(value))
            if key == "sync_interval_minutes":
                value = int(value)
            if key == "port":
                value = int(value)
            fields[key] = value
        if not fields:
            return
        fields["updated_at"] = iso_now()
        assignments = ", ".join(f"{key} = ?" for key in fields)
        with self.db.connect() as conn:
            conn.execute(
                f"UPDATE accounts SET {assignments} WHERE id = ?",
                (*fields.values(), account_id),
            )

    def delete_account(self, account_id: int) -> dict[str, Any] | None:
        account = self.get_account(account_id)
        with self.db.connect() as conn:
            conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
        return account

    def set_account_status(
        self,
        account_id: int,
        status: str,
        error: str | None = None,
        touch_sync: bool = False,
    ) -> None:
        fields = ["status = ?", "last_error = ?", "updated_at = ?"]
        params: list[Any] = [status, error, iso_now()]
        if touch_sync:
            fields.append("last_sync_at = ?")
            params.append(iso_now())
        params.append(account_id)
        with self.db.connect() as conn:
            conn.execute(f"UPDATE accounts SET {', '.join(fields)} WHERE id = ?", params)

    def accounts_due_for_sync(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM accounts
                 WHERE sync_enabled = 1
                   AND sync_interval_minutes > 0
                   AND (
                        last_sync_at IS NULL
                        OR datetime(last_sync_at) <=
                           datetime('now', '-' || sync_interval_minutes || ' minutes')
                   )
                 ORDER BY id
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def list_scheduled_accounts(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, name, last_sync_at, sync_interval_minutes
                  FROM accounts
                 WHERE sync_enabled = 1 AND sync_interval_minutes > 0
                 ORDER BY id
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def list_account_ids(self) -> list[int]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT id FROM accounts ORDER BY id").fetchall()
        return [int(row["id"]) for row in rows]

    def count_accounts(self) -> int:
        with self.db.connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM accounts").fetchone()
        return int(row["n"] if row else 0)

    # ------------------------------------------------------------------
    # Runtime settings
    # ------------------------------------------------------------------
    def get_settings(self) -> dict[str, str]:
        data = dict(DEFAULT_SETTINGS)
        with self.db.connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        for row in rows:
            key = str(row["key"])
            if key in SETTINGS_KEYS:
                data[key] = str(row["value"])
        return data

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        if key not in SETTINGS_KEYS:
            return default
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
        if row is not None:
            return str(row["value"])
        return DEFAULT_SETTINGS.get(key, default)

    def update_settings(self, values: dict[str, Any]) -> None:
        fields = {key: value for key, value in values.items() if key in SETTINGS_KEYS}
        if not fields:
            return
        now = iso_now()
        with self.db.connect() as conn:
            for key, value in fields.items():
                conn.execute(
                    """
                    INSERT INTO settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (key, str(value), now),
                )

    def set_setting(self, key: str, value: Any) -> None:
        self.update_settings({key: value})

    # ------------------------------------------------------------------
    # Folders
    # ------------------------------------------------------------------
    def get_folder(self, account_id: int, remote_name: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM folders WHERE account_id = ? AND remote_name = ?",
                (account_id, remote_name),
            ).fetchone()
        return self._folder(row)

    def get_folder_by_id(
        self, folder_id: int, account_id: int | None = None
    ) -> dict[str, Any] | None:
        if account_id is None:
            sql = "SELECT * FROM folders WHERE id = ?"
            params: tuple[Any, ...] = (folder_id,)
        else:
            sql = "SELECT * FROM folders WHERE id = ? AND account_id = ?"
            params = (folder_id, account_id)
        with self.db.connect() as conn:
            row = conn.execute(sql, params).fetchone()
        return self._folder(row)

    def list_folders(self, account_id: int, include_missing: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM folders WHERE account_id = ?"
        params: list[Any] = [account_id]
        if not include_missing:
            sql += " AND remote_missing = 0"
        sql += " ORDER BY lower(remote_name), id"
        with self.db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._folder(row) for row in rows if row]

    def list_selectable_folders(self, account_id: int) -> list[dict[str, Any]]:
        return [f for f in self.list_folders(account_id) if f["selectable"]]

    def upsert_folder(
        self,
        account_id: int,
        *,
        remote_name: str,
        name: str,
        path_parts: list[str],
        delimiter: str | None,
        flags: list[str],
        special_use: str | None,
        selectable: bool,
        parent_id: int | None,
        storage_path: str,
    ) -> int:
        now = iso_now()
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT id FROM folders WHERE account_id = ? AND remote_name = ?",
                (account_id, remote_name),
            ).fetchone()
            fields = (
                name,
                json.dumps(path_parts, ensure_ascii=False),
                delimiter,
                json.dumps(flags, ensure_ascii=False),
                special_use,
                int(selectable),
                parent_id,
                storage_path,
                now,
            )
            if row:
                folder_id = int(row["id"])
                conn.execute(
                    """
                    UPDATE folders
                       SET name = ?, path_parts = ?, delimiter = ?, flags = ?,
                           special_use = ?, selectable = ?, parent_id = ?,
                           storage_path = ?, remote_missing = 0, updated_at = ?
                     WHERE id = ?
                    """,
                    (*fields, folder_id),
                )
            else:
                cursor = conn.execute(
                    """
                    INSERT INTO folders
                           (account_id, remote_name, name, path_parts, delimiter,
                            flags, special_use, selectable, parent_id, storage_path,
                            remote_missing, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                    """,
                    (account_id, remote_name, *fields, now),
                )
                folder_id = int(cursor.lastrowid)
        return folder_id

    def mark_folder_missing(self, folder_id: int) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE folders SET remote_missing = 1, updated_at = ? "
                "WHERE id = ? AND remote_missing = 0",
                (iso_now(), folder_id),
            )

    def mark_folder_messages_remote_deleted(self, folder_id: int) -> int:
        """Mark all non-deleted messages in a folder as remote_deleted.

        Used when a folder disappears from IMAP so the regular
        auto_purge_days policy can clean the local copies up later.
        """
        now = iso_now()
        with self.db.connect() as conn:
            cursor = conn.execute(
                """
                UPDATE messages
                   SET remote_deleted = 1,
                       remote_deleted_at = COALESCE(remote_deleted_at, ?),
                       updated_at = ?
                 WHERE folder_id = ? AND remote_deleted = 0
                """,
                (now, now, int(folder_id)),
            )
            return int(cursor.rowcount or 0)

    def update_folder_sync_state(
        self,
        folder_id: int,
        uidvalidity: int,
        last_synced_at: str | None = None,
    ) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE folders SET uidvalidity = ?, last_synced_at = ?, "
                "updated_at = ? WHERE id = ?",
                (uidvalidity, last_synced_at or iso_now(), iso_now(), folder_id),
            )

    def folder_counts(self, account_id: int) -> dict[int, dict[str, int]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT folder_id, COUNT(*) AS message_count,
                       COALESCE(SUM(size), 0) AS total_size,
                       SUM(CASE WHEN remote_deleted = 1 THEN 1 ELSE 0 END) AS deleted_count,
                       COALESCE(SUM(CASE WHEN remote_deleted = 1 THEN size ELSE 0 END), 0)
                           AS deleted_size
                  FROM messages
                 WHERE account_id = ?
                 GROUP BY folder_id
                """,
                (account_id,),
            ).fetchall()
        return {
            int(row["folder_id"]): {
                "message_count": int(row["message_count"]),
                "total_size": int(row["total_size"]),
                "deleted_count": int(row["deleted_count"] or 0),
                "deleted_size": int(row["deleted_size"] or 0),
            }
            for row in rows
        }

    def account_message_stats(self, account_id: int) -> dict[str, int]:
        with self.db.connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS message_count,
                       COALESCE(SUM(size), 0) AS total_size,
                       SUM(CASE WHEN remote_deleted = 1 THEN 1 ELSE 0 END) AS deleted_count,
                       COALESCE(SUM(CASE WHEN remote_deleted = 1 THEN size ELSE 0 END), 0)
                           AS deleted_size
                  FROM messages
                 WHERE account_id = ?
                """,
                (account_id,),
            ).fetchone()
        return {
            "message_count": int(row["message_count"] if row else 0),
            "total_size": int(row["total_size"] if row else 0),
            "deleted_count": int((row["deleted_count"] or 0) if row else 0),
            "deleted_size": int((row["deleted_size"] or 0) if row else 0),
        }

    @staticmethod
    def _folder(row: Any) -> dict[str, Any] | None:
        if not row:
            return None
        data = dict(row)
        data["path_parts"] = _json_list(data.get("path_parts"))
        data["flags"] = _json_list(data.get("flags"))
        data["selectable"] = bool(data.get("selectable"))
        data["remote_missing"] = bool(data.get("remote_missing"))
        data["depth"] = max(0, len(data["path_parts"]) - 1)
        return data

    # ------------------------------------------------------------------
    # Messages
    # ------------------------------------------------------------------
    def existing_messages_for_folder(self, folder_id: int) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, local_id, uid, uidvalidity, sha256, flags, storage_path,
                       internal_date, remote_deleted
                  FROM messages
                 WHERE folder_id = ?
                 ORDER BY id
                """,
                (folder_id,),
            ).fetchall()
        result = []
        for row in rows:
            data = dict(row)
            data["flags"] = _json_list(data.get("flags"))
            result.append(data)
        return result

    def get_message_by_uid(
        self, folder_id: int, uidvalidity: int, uid: int
    ) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM messages
                 WHERE folder_id = ? AND uidvalidity = ? AND uid = ?
                """,
                (folder_id, uidvalidity, uid),
            ).fetchone()
        return self._message(row)

    def insert_message(self, values: dict[str, Any]) -> int:
        now = iso_now()
        remote_deleted = bool(values.get("remote_deleted", False))
        remote_deleted_at = values.get("remote_deleted_at")
        if remote_deleted and not remote_deleted_at:
            remote_deleted_at = now
        payload = {
            "local_id": values.get("local_id") or uuid.uuid4().hex,
            "account_id": values["account_id"],
            "folder_id": values["folder_id"],
            "uid": int(values["uid"]),
            "uidvalidity": int(values.get("uidvalidity", 0)),
            "message_id": values.get("message_id"),
            "subject": values.get("subject"),
            "from_addr": values.get("from_addr"),
            "to_addr": values.get("to_addr"),
            "cc_addr": values.get("cc_addr"),
            "date_utc": values.get("date_utc"),
            "internal_date": values.get("internal_date"),
            "size": int(values.get("size", 0)),
            "flags": json.dumps(values.get("flags", []), ensure_ascii=False),
            "sha256": values["sha256"],
            "storage_path": values["storage_path"],
            "remote_deleted": int(remote_deleted),
            "remote_deleted_at": remote_deleted_at,
            "created_at": now,
            "updated_at": now,
        }
        columns = ", ".join(payload)
        placeholders = ", ".join("?" for _ in payload)
        with self.db.connect() as conn:
            cursor = conn.execute(
                f"INSERT INTO messages ({columns}) VALUES ({placeholders})",
                tuple(payload.values()),
            )
            return int(cursor.lastrowid)

    def update_message_from_remote(self, message_id: int, values: dict[str, Any]) -> None:
        allowed = {
            "uid",
            "uidvalidity",
            "message_id",
            "subject",
            "from_addr",
            "to_addr",
            "cc_addr",
            "date_utc",
            "internal_date",
            "size",
            "sha256",
            "storage_path",
            "remote_deleted",
        }
        fields: dict[str, Any] = {}
        for key, value in values.items():
            if key in allowed:
                fields[key] = value
        if "flags" in values:
            fields["flags"] = json.dumps(values["flags"], ensure_ascii=False)
        if "remote_deleted" in fields:
            deleted = bool(fields["remote_deleted"])
            fields["remote_deleted"] = int(deleted)
            fields["remote_deleted_at"] = iso_now() if deleted else None
        if not fields:
            return
        fields["updated_at"] = iso_now()
        assignments = ", ".join(f"{key} = ?" for key in fields)
        with self.db.connect() as conn:
            conn.execute(
                f"UPDATE messages SET {assignments} WHERE id = ?",
                (*fields.values(), message_id),
            )

    def update_message_flags(self, message_id: int, flags: list[str]) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE messages SET flags = ?, updated_at = ? WHERE id = ?",
                (json.dumps(flags, ensure_ascii=False), iso_now(), message_id),
            )

    def set_message_remote_deleted(self, message_id: int, deleted: bool) -> None:
        now = iso_now()
        with self.db.connect() as conn:
            if deleted:
                conn.execute(
                    "UPDATE messages SET remote_deleted = 1, "
                    "remote_deleted_at = COALESCE(remote_deleted_at, ?), "
                    "updated_at = ? WHERE id = ?",
                    (now, now, message_id),
                )
            else:
                conn.execute(
                    "UPDATE messages SET remote_deleted = 0, remote_deleted_at = NULL, "
                    "updated_at = ? WHERE id = ?",
                    (now, message_id),
                )

    def update_message_sync_state(
        self, message_id: int, *, flags: list[str], remote_deleted: bool
    ) -> None:
        """Update flags and remote_deleted state in a single DB write."""
        now = iso_now()
        with self.db.connect() as conn:
            if remote_deleted:
                conn.execute(
                    """
                    UPDATE messages
                       SET flags = ?,
                           remote_deleted = 1,
                           remote_deleted_at = COALESCE(remote_deleted_at, ?),
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (json.dumps(flags, ensure_ascii=False), now, now, message_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE messages
                       SET flags = ?,
                           remote_deleted = 0,
                           remote_deleted_at = NULL,
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (json.dumps(flags, ensure_ascii=False), now, message_id),
                )

    def list_messages(
        self,
        account_id: int,
        *,
        folder_id: int | None = None,
        query: str | None = None,
        page: int = 1,
        per_page: int = 50,
    ) -> tuple[list[dict[str, Any]], int]:
        where = ["m.account_id = ?"]
        params: list[Any] = [account_id]
        if folder_id is not None:
            where.append("m.folder_id = ?")
            params.append(folder_id)
        if query and query.strip():
            pattern = _like_contains(query.strip())
            where.append(
                "(m.subject LIKE ? ESCAPE '\\' OR m.from_addr LIKE ? ESCAPE '\\' "
                "OR m.to_addr LIKE ? ESCAPE '\\' OR m.cc_addr LIKE ? ESCAPE '\\' "
                "OR m.message_id LIKE ? ESCAPE '\\')"
            )
            params.extend([pattern] * 5)
        where_sql = " AND ".join(where)
        offset = max(0, (page - 1) * per_page)
        with self.db.connect() as conn:
            total_row = conn.execute(
                f"SELECT COUNT(*) AS n FROM messages m WHERE {where_sql}", params
            ).fetchone()
            rows = conn.execute(
                f"""
                SELECT m.*, f.remote_name AS folder_remote_name,
                       f.path_parts AS folder_path_parts
                  FROM messages m
                  JOIN folders f ON f.id = m.folder_id
                 WHERE {where_sql}
                 ORDER BY COALESCE(m.date_utc, m.internal_date, m.created_at) DESC, m.id DESC
                 LIMIT ? OFFSET ?
                """,
                [*params, per_page, offset],
            ).fetchall()
        total = int(total_row["n"] if total_row else 0)
        return [self._message(row) for row in rows if row], total

    def get_message(self, account_id: int, message_id: int) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                """
                SELECT m.*, f.remote_name AS folder_remote_name,
                       f.path_parts AS folder_path_parts, f.account_id AS folder_account_id
                  FROM messages m
                  JOIN folders f ON f.id = m.folder_id
                 WHERE m.id = ? AND m.account_id = ?
                """,
                (message_id, account_id),
            ).fetchone()
        return self._message(row)

    def get_messages_by_ids(self, account_id: int, ids: Iterable[int]) -> list[dict[str, Any]]:
        values = sorted({int(value) for value in ids})
        if not values:
            return []
        result: list[dict[str, Any]] = []
        with self.db.connect() as conn:
            for start in range(0, len(values), 500):
                chunk = values[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT m.*, f.remote_name AS folder_remote_name,
                           f.path_parts AS folder_path_parts
                      FROM messages m
                      JOIN folders f ON f.id = m.folder_id
                     WHERE m.account_id = ? AND m.id IN ({placeholders})
                     ORDER BY m.id
                    """,
                    [account_id, *chunk],
                ).fetchall()
                result.extend(self._message(row) for row in rows if row)
        return result

    def iter_export_messages(
        self,
        account_id: int,
        *,
        folder_ids: Iterable[int] | None = None,
        message_ids: Iterable[int] | None = None,
        only_missing: bool = False,
        batch_size: int = 200,
    ) -> Iterator[dict[str, Any]]:
        folders = sorted({int(value) for value in (folder_ids or [])})
        messages = sorted({int(value) for value in (message_ids or [])})

        if messages:
            for start in range(0, len(messages), 500):
                chunk = messages[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                where = [f"m.account_id = ? AND m.id IN ({placeholders})"]
                params: list[Any] = [account_id, *chunk]
                if only_missing:
                    where.append("m.remote_deleted = 1")
                with self.db.connect() as conn:
                    rows = conn.execute(
                        f"""
                        SELECT m.*, f.remote_name AS folder_remote_name,
                               f.path_parts AS folder_path_parts,
                               f.delimiter AS folder_delimiter
                          FROM messages m
                          JOIN folders f ON f.id = m.folder_id
                         WHERE {' AND '.join(where)}
                         ORDER BY m.id
                        """,
                        params,
                    ).fetchall()
                for row in rows:
                    yield self._message(row)
            return

        folder_sql = ""
        folder_params: list[Any] = []
        if folders:
            placeholders = ",".join("?" for _ in folders)
            folder_sql = f" AND m.folder_id IN ({placeholders})"
            folder_params = folders
        missing_sql = " AND m.remote_deleted = 1" if only_missing else ""

        last_id = 0
        while True:
            with self.db.connect() as conn:
                rows = conn.execute(
                    f"""
                    SELECT m.*, f.remote_name AS folder_remote_name,
                           f.path_parts AS folder_path_parts,
                           f.delimiter AS folder_delimiter
                      FROM messages m
                      JOIN folders f ON f.id = m.folder_id
                     WHERE m.account_id = ? AND m.id > ? {folder_sql}{missing_sql}
                     ORDER BY m.id
                     LIMIT ?
                    """,
                    [account_id, last_id, *folder_params, batch_size],
                ).fetchall()
            if not rows:
                break
            for row in rows:
                last_id = int(row["id"])
                yield self._message(row)

    def count_export_messages(
        self,
        account_id: int,
        *,
        folder_ids: Iterable[int] | None = None,
        message_ids: Iterable[int] | None = None,
        only_missing: bool = False,
    ) -> int:
        folders = sorted({int(value) for value in (folder_ids or [])})
        messages = sorted({int(value) for value in (message_ids or [])})
        where = ["account_id = ?"]
        params: list[Any] = [account_id]
        if messages:
            placeholders = ",".join("?" for _ in messages)
            where.append(f"id IN ({placeholders})")
            params.extend(messages)
        elif folders:
            placeholders = ",".join("?" for _ in folders)
            where.append(f"folder_id IN ({placeholders})")
            params.extend(folders)
        if only_missing:
            where.append("remote_deleted = 1")
        with self.db.connect() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) AS n FROM messages WHERE {' AND '.join(where)}", params
            ).fetchone()
        return int(row["n"] if row else 0)

    def total_messages(self) -> tuple[int, int]:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS total_size FROM messages"
            ).fetchone()
        return (
            int(row["n"] if row else 0),
            int(row["total_size"] if row else 0),
        )

    def list_messages_for_purge(
        self,
        account_id: int,
        *,
        folder_id: int | None = None,
        remote_deleted_only: bool = False,
        deleted_before: str | None = None,
    ) -> list[dict[str, Any]]:
        where = ["account_id = ?"]
        params: list[Any] = [account_id]
        if folder_id is not None:
            where.append("folder_id = ?")
            params.append(int(folder_id))
        if remote_deleted_only:
            where.append("remote_deleted = 1")
        if deleted_before:
            where.append("remote_deleted_at IS NOT NULL AND remote_deleted_at <= ?")
            params.append(deleted_before)
        with self.db.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, storage_path, size, remote_deleted_at
                  FROM messages
                 WHERE {' AND '.join(where)}
                 ORDER BY id
                """,
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def delete_messages(self, message_ids: Iterable[int]) -> int:
        values = sorted({int(value) for value in message_ids})
        if not values:
            return 0
        deleted = 0
        with self.db.connect() as conn:
            for start in range(0, len(values), 500):
                chunk = values[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                cursor = conn.execute(
                    f"DELETE FROM messages WHERE id IN ({placeholders})", chunk
                )
                deleted += int(cursor.rowcount or 0)
        return deleted

    @staticmethod
    def _message(row: Any) -> dict[str, Any] | None:
        if not row:
            return None
        data = dict(row)
        data["flags"] = _json_list(data.get("flags"))
        data["remote_deleted"] = bool(data.get("remote_deleted"))
        if "folder_path_parts" in data and data["folder_path_parts"]:
            data["folder_path_parts"] = _json_list(data["folder_path_parts"])
        return data

    # ------------------------------------------------------------------
    # Jobs
    # ------------------------------------------------------------------
    def create_job(
        self,
        kind: str,
        account_id: int | None = None,
        target_account_id: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        job_id = uuid.uuid4().hex
        now = iso_now()
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs
                       (id, kind, status, account_id, target_account_id, details, created_at)
                VALUES (?, ?, 'queued', ?, ?, ?, ?)
                """,
                (
                    job_id,
                    kind,
                    account_id,
                    target_account_id,
                    json.dumps(details or {}, ensure_ascii=False),
                    now,
                ),
            )
        job = self.get_job(job_id)
        assert job is not None
        return job

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._job(row)

    def list_jobs(self, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [self._job(row) for row in rows if row]

    def list_account_jobs(self, account_id: int, limit: int = 10) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM jobs
                 WHERE account_id = ? OR target_account_id = ?
                 ORDER BY created_at DESC LIMIT ?
                """,
                (account_id, account_id, limit),
            ).fetchall()
        return [self._job(row) for row in rows if row]

    def count_jobs(self) -> int:
        with self.db.connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM jobs").fetchone()
        return int(row["n"] if row else 0)

    def get_active_jobs(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE status IN ('queued', 'running') "
                "ORDER BY created_at ASC"
            ).fetchall()
        return [self._job(row) for row in rows if row]

    def has_active_sync(self, account_id: int) -> bool:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM jobs WHERE kind = 'sync' AND account_id = ? "
                "AND status IN ('queued', 'running') LIMIT 1",
                (int(account_id),),
            ).fetchone()
        return row is not None

    def has_active_export(self, source_account_id: int, target_account_id: int) -> bool:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM jobs WHERE kind = 'export' AND account_id = ? "
                "AND target_account_id = ? AND status IN ('queued', 'running') LIMIT 1",
                (int(source_account_id), int(target_account_id)),
            ).fetchone()
        return row is not None

    def has_active_test(self, account_id: int) -> bool:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM jobs WHERE kind = 'test' AND account_id = ? "
                "AND status IN ('queued', 'running') LIMIT 1",
                (int(account_id),),
            ).fetchone()
        return row is not None

    def delete_jobs_older_than(self, cutoff_iso: str) -> int:
        with self.db.connect() as conn:
            cursor = conn.execute(
                """
                DELETE FROM jobs
                 WHERE status NOT IN ('queued', 'running')
                   AND COALESCE(finished_at, created_at) < ?
                """,
                (cutoff_iso,),
            )
            return int(cursor.rowcount or 0)

    def update_job(self, job_id: str, values: dict[str, Any]) -> None:
        allowed = {
            "status",
            "progress_total",
            "progress_done",
            "message",
            "started_at",
            "finished_at",
            "cancel_requested",
        }
        fields = {key: value for key, value in values.items() if key in allowed}
        if not fields:
            return
        assignments = ", ".join(f"{key} = ?" for key in fields)
        with self.db.connect() as conn:
            conn.execute(
                f"UPDATE jobs SET {assignments} WHERE id = ?",
                (*fields.values(), job_id),
            )

    def merge_job_details(self, job_id: str, values: dict[str, Any]) -> None:
        """Merge fields into ``jobs.details`` atomically.

        Worker heartbeats and the web watchdog can write details concurrently,
        so a plain read-modify-write would lose fields from one of them.
        """
        if not values:
            return
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT details FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                return
            try:
                details = json.loads(row["details"] or "{}")
            except (TypeError, ValueError):
                details = {}
            if not isinstance(details, dict):
                details = {}
            details.update(values)
            conn.execute(
                "UPDATE jobs SET details = ? WHERE id = ?",
                (json.dumps(details, ensure_ascii=False), job_id),
            )

    def claim_job(self, job_id: str) -> str:
        """Atomically claim a queued job for a single worker process.

        Returns ``claimed``, ``cancelled``, ``skip`` or ``missing``.  A job with
        ``cancel_requested`` is finalized as cancelled and never started.
        """
        now = iso_now()
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT status, cancel_requested FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                return "missing"
            if row["cancel_requested"]:
                if row["status"] in {"queued", "running"}:
                    conn.execute(
                        "UPDATE jobs SET status = 'cancelled', finished_at = ?, "
                        "message = 'Скасовано до запуску' WHERE id = ?",
                        (now, job_id),
                    )
                return "cancelled"
            if row["status"] != "queued":
                return "skip"
            cursor = conn.execute(
                "UPDATE jobs SET status = 'running', started_at = ? "
                "WHERE id = ? AND status = 'queued'",
                (now, job_id),
            )
            return "claimed" if int(cursor.rowcount or 0) > 0 else "skip"

    def start_job(self, job_id: str) -> None:
        self.update_job(job_id, {"status": "running", "started_at": iso_now()})

    def add_job_total(self, job_id: str, amount: int) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE jobs SET progress_total = progress_total + ? WHERE id = ?",
                (max(0, amount), job_id),
            )

    def set_job_progress(self, job_id: str, done: int, message: str | None = None) -> None:
        fields = ["progress_done = ?"]
        params: list[Any] = [max(0, done)]
        if message is not None:
            fields.append("message = ?")
            params.append(message)
        params.append(job_id)
        with self.db.connect() as conn:
            conn.execute(f"UPDATE jobs SET {', '.join(fields)} WHERE id = ?", params)

    def advance_job_progress(
        self, job_id: str, amount: int, message: str | None = None
    ) -> None:
        amount = max(0, int(amount))
        if not amount:
            return
        fields = ["progress_done = progress_done + ?"]
        params: list[Any] = [amount]
        if message is not None:
            fields.append("message = ?")
            params.append(message)
        params.append(job_id)
        with self.db.connect() as conn:
            conn.execute(f"UPDATE jobs SET {', '.join(fields)} WHERE id = ?", params)

    def append_job_log(self, job_id: str, line: str) -> None:
        entry = f"[{log_timestamp()}] {line.rstrip()}\n"
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE jobs SET log = substr(COALESCE(log, '') || ?, -200000) WHERE id = ?",
                (entry, job_id),
            )

    def finish_job(self, job_id: str, status: str, message: str, error: str | None = None) -> None:
        self.finish_job_if_active(job_id, status, message, error=error)

    def finish_job_if_active(
        self,
        job_id: str,
        status: str,
        message: str,
        error: str | None = None,
        *,
        allowed: tuple[str, ...] = ("queued", "running"),
    ) -> bool:
        """Finalize a job only if it is still active.

        Prevents a late watchdog/worker write from overwriting a job that was
        already cancelled or completed by the other side.
        """
        log = ""
        if error:
            log = f"ERROR: {error}\n"
        placeholders = ", ".join("?" for _ in allowed)
        with self.db.connect() as conn:
            cursor = conn.execute(
                f"""
                UPDATE jobs
                   SET status = ?, message = ?, finished_at = ?,
                       log = substr(COALESCE(log, '') || ?, -200000)
                 WHERE id = ? AND status IN ({placeholders})
                """,
                (status, message, iso_now(), log, job_id, *allowed),
            )
        return int(cursor.rowcount or 0) > 0

    def request_cancel(self, job_id: str) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE jobs SET cancel_requested = 1 "
                "WHERE id = ? AND status IN ('queued', 'running')",
                (job_id,),
            )

    def is_cancel_requested(self, job_id: str) -> bool:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT cancel_requested FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
        return bool(row and row["cancel_requested"])

    def mark_interrupted_jobs(self) -> int:
        with self.db.connect() as conn:
            cursor = conn.execute(
                """
                UPDATE jobs
                   SET status = 'error', finished_at = ?,
                       message = 'Перервано під час зупинки сервера',
                       log = substr(COALESCE(log, '') || ?, -200000)
                 WHERE status IN ('queued', 'running')
                """,
                (iso_now(), f"[{log_timestamp()}] ERROR: Перервано під час зупинки сервера\n"),
            )
            conn.execute(
                "UPDATE accounts SET status = 'error', last_error = ?, updated_at = ? "
                "WHERE status = 'syncing'",
                ("Синхронізацію перервано під час зупинки сервера", iso_now()),
            )
            conn.execute(
                "UPDATE accounts SET status = 'error', last_error = ?, updated_at = ? "
                "WHERE status = 'checking'",
                ("Перевірку з'єднання перервано під час зупинки сервера", iso_now()),
            )
            return int(cursor.rowcount or 0)

    @staticmethod
    def _job(row: Any) -> dict[str, Any] | None:
        if not row:
            return None
        data = dict(row)
        try:
            parsed = json.loads(data.get("details") or "{}")
        except (TypeError, ValueError):
            parsed = {}
        data["details"] = parsed if isinstance(parsed, dict) else {}
        data["cancel_requested"] = bool(data.get("cancel_requested"))
        total = int(data.get("progress_total") or 0)
        done = int(data.get("progress_done") or 0)
        data["progress_percent"] = min(100, int(done * 100 / total)) if total else 0
        return data

    # ------------------------------------------------------------------
    # Export mapping
    # ------------------------------------------------------------------
    def get_export_record(
        self, source_message_id: int, target_account_id: int, target_folder: str
    ) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                """
                SELECT source_message_id, target_account_id, target_folder,
                       target_uid, target_uidvalidity, append_response, created_at
                  FROM export_map
                 WHERE source_message_id = ? AND target_account_id = ? AND target_folder = ?
                """,
                (source_message_id, target_account_id, target_folder),
            ).fetchone()
        return dict(row) if row else None

    def export_exists(
        self, source_message_id: int, target_account_id: int, target_folder: str
    ) -> bool:
        return self.get_export_record(source_message_id, target_account_id, target_folder) is not None

    def record_export(
        self,
        source_message_id: int,
        target_account_id: int,
        target_folder: str,
        target_uid: int | None,
        target_uidvalidity: int | None,
        append_response: str | None,
    ) -> None:
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO export_map
                       (source_message_id, target_account_id, target_folder,
                        target_uid, target_uidvalidity, append_response, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_message_id, target_account_id, target_folder)
                DO UPDATE SET
                    target_uid = excluded.target_uid,
                    target_uidvalidity = excluded.target_uidvalidity,
                    append_response = excluded.append_response,
                    created_at = excluded.created_at
                """,
                (
                    source_message_id,
                    target_account_id,
                    target_folder,
                    target_uid,
                    target_uidvalidity,
                    append_response,
                    iso_now(),
                ),
            )

    def count_exported(self, target_account_id: int) -> int:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM export_map WHERE target_account_id = ?",
                (target_account_id,),
            ).fetchone()
        return int(row["n"] if row else 0)

    # ------------------------------------------------------------------
    # Dashboard
    # ------------------------------------------------------------------
    def dashboard_stats(self) -> dict[str, int]:
        with self.db.connect() as conn:
            account_row = conn.execute("SELECT COUNT(*) AS n FROM accounts").fetchone()
            folder_row = conn.execute(
                "SELECT COUNT(*) AS n FROM folders WHERE remote_missing = 0"
            ).fetchone()
            message_row = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS total_size FROM messages"
            ).fetchone()
            job_row = conn.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE status IN ('queued', 'running')"
            ).fetchone()
            insecure_row = conn.execute(
                "SELECT COUNT(*) AS n FROM accounts WHERE verify_tls = 0 OR ssl_mode = 'none'"
            ).fetchone()
        return {
            "accounts": int(account_row["n"] if account_row else 0),
            "folders": int(folder_row["n"] if folder_row else 0),
            "messages": int(message_row["n"] if message_row else 0),
            "total_size": int(message_row["total_size"] if message_row else 0),
            "active_jobs": int(job_row["n"] if job_row else 0),
            "insecure_accounts": int(insecure_row["n"] if insecure_row else 0),
        }
