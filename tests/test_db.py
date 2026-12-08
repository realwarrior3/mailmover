from __future__ import annotations

import sqlite3

from app.db import Database


def test_initialize_migrates_version_1_folders_table(tmp_path):
    path = tmp_path / "old.sqlite3"
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE folders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            remote_name TEXT NOT NULL,
            name TEXT NOT NULL,
            path_parts TEXT NOT NULL DEFAULT '[]',
            delimiter TEXT,
            flags TEXT NOT NULL DEFAULT '[]',
            special_use TEXT,
            selectable INTEGER NOT NULL DEFAULT 1,
            uidvalidity INTEGER,
            remote_missing INTEGER NOT NULL DEFAULT 0,
            last_synced_at TEXT,
            storage_path TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(account_id, remote_name)
        );
        """
    )
    connection.commit()
    connection.close()

    database = Database(path)
    database.initialize()

    connection = sqlite3.connect(path)
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(folders)").fetchall()
    }
    indexes = {
        row[1] for row in connection.execute("PRAGMA index_list(folders)").fetchall()
    }
    user_version = connection.execute("PRAGMA user_version").fetchone()[0]
    connection.close()

    assert "parent_id" in columns
    assert "idx_folders_parent" in indexes
    assert user_version == 3
    assert database.check() is True


def test_initialize_migrates_version_2_messages_and_adds_settings(tmp_path):
    path = tmp_path / "old-v2.sqlite3"
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            local_id TEXT NOT NULL UNIQUE,
            account_id INTEGER NOT NULL,
            folder_id INTEGER NOT NULL,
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
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO messages
            (local_id, account_id, folder_id, uid, sha256, storage_path,
             remote_deleted, created_at, updated_at)
        VALUES
            ('one', 1, 1, 1, 'hash', 'a.eml', 1,
             '2024-01-01T00:00:00+00:00', '2024-01-02T00:00:00+00:00');
        """
    )
    connection.commit()
    connection.close()

    database = Database(path)
    database.initialize()

    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(messages)").fetchall()
    }
    row = connection.execute(
        "SELECT remote_deleted_at FROM messages WHERE local_id = 'one'"
    ).fetchone()
    settings_table = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'settings'"
    ).fetchone()
    user_version = connection.execute("PRAGMA user_version").fetchone()[0]
    connection.close()

    assert "remote_deleted_at" in columns
    assert row["remote_deleted_at"] == "2024-01-02T00:00:00+00:00"
    assert settings_table is not None
    assert user_version == 3
