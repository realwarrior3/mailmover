from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA_VERSION = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    email TEXT NOT NULL DEFAULT '',
    host TEXT NOT NULL,
    port INTEGER NOT NULL DEFAULT 993,
    username TEXT NOT NULL,
    password_enc TEXT NOT NULL,
    ssl_mode TEXT NOT NULL DEFAULT 'ssl'
        CHECK (ssl_mode IN ('ssl', 'starttls', 'none')),
    verify_tls INTEGER NOT NULL DEFAULT 1,
    allow_legacy_tls INTEGER NOT NULL DEFAULT 0,
    sync_enabled INTEGER NOT NULL DEFAULT 1,
    sync_interval_minutes INTEGER NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'new',
    last_sync_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS folders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    remote_name TEXT NOT NULL,
    name TEXT NOT NULL,
    path_parts TEXT NOT NULL DEFAULT '[]',
    delimiter TEXT,
    flags TEXT NOT NULL DEFAULT '[]',
    special_use TEXT,
    selectable INTEGER NOT NULL DEFAULT 1,
    parent_id INTEGER REFERENCES folders(id) ON DELETE SET NULL,
    uidvalidity INTEGER,
    remote_missing INTEGER NOT NULL DEFAULT 0,
    last_synced_at TEXT,
    storage_path TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(account_id, remote_name)
);

CREATE INDEX IF NOT EXISTS idx_folders_account ON folders(account_id, remote_missing);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    local_id TEXT NOT NULL UNIQUE,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    folder_id INTEGER NOT NULL REFERENCES folders(id) ON DELETE CASCADE,
    uid INTEGER NOT NULL,
    uidvalidity INTEGER NOT NULL DEFAULT 0,
    message_id TEXT,
    subject TEXT,
    from_addr TEXT,
    to_addr TEXT,
    cc_addr TEXT,
    date_utc TEXT,
    internal_date TEXT,
    size INTEGER NOT NULL DEFAULT 0,
    flags TEXT NOT NULL DEFAULT '[]',
    sha256 TEXT NOT NULL,
    storage_path TEXT NOT NULL,
    remote_deleted INTEGER NOT NULL DEFAULT 0,
    remote_deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(folder_id, uidvalidity, uid)
);

CREATE INDEX IF NOT EXISTS idx_messages_folder_uid
    ON messages(folder_id, uidvalidity, uid);
CREATE INDEX IF NOT EXISTS idx_messages_account_date
    ON messages(account_id, date_utc DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_messages_folder_date
    ON messages(folder_id, date_utc DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_messages_folder_sha
    ON messages(folder_id, sha256);
CREATE INDEX IF NOT EXISTS idx_messages_message_id
    ON messages(message_id);

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('sync', 'export')),
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'success', 'partial', 'error', 'cancelled')),
    account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
    target_account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
    progress_total INTEGER NOT NULL DEFAULT 0,
    progress_done INTEGER NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    log TEXT NOT NULL DEFAULT '',
    details TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_account ON jobs(account_id, created_at DESC);

CREATE TABLE IF NOT EXISTS export_map (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    target_account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    target_folder TEXT NOT NULL,
    target_uid INTEGER,
    target_uidvalidity INTEGER,
    append_response TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(source_message_id, target_account_id, target_folder)
);

CREATE INDEX IF NOT EXISTS idx_export_map_target
    ON export_map(target_account_id, target_folder);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


class Database:
    def __init__(self, path: Path | str):
        self.path = Path(path)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.executescript(SCHEMA)
            self._migrate(conn)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @staticmethod
    def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
        return {
            str(row["name"]) if isinstance(row, sqlite3.Row) else str(row[1])
            for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }

    @classmethod
    def _migrate(cls, conn: sqlite3.Connection) -> None:
        # Databases created before v2 do not have folders.parent_id.
        folder_columns = cls._columns(conn, "folders")
        if "parent_id" not in folder_columns:
            conn.execute(
                "ALTER TABLE folders ADD COLUMN parent_id INTEGER "
                "REFERENCES folders(id) ON DELETE SET NULL"
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_folders_parent ON folders(parent_id)"
        )

        # Databases created before v3 do not track when a message disappeared
        # from the server.  Without that timestamp auto-purge has no baseline.
        message_columns = cls._columns(conn, "messages")
        if "remote_deleted_at" not in message_columns:
            conn.execute("ALTER TABLE messages ADD COLUMN remote_deleted_at TEXT")
            conn.execute(
                "UPDATE messages SET remote_deleted_at = COALESCE(updated_at, created_at) "
                "WHERE remote_deleted = 1 AND remote_deleted_at IS NULL"
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_remote_deleted "
            "ON messages(remote_deleted, remote_deleted_at)"
        )

    def check(self) -> bool:
        try:
            with self.connect() as conn:
                conn.execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:
            return False
