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
    assert user_version == 2
    assert database.check() is True
