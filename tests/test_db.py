from __future__ import annotations

import sqlite3

from app.db import Database


def test_initialize_creates_final_schema(tmp_path):
    path = tmp_path / "mailmover.sqlite3"
    database = Database(path)

    database.initialize()
    database.initialize()  # idempotent for fresh DB

    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row

    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    folder_columns = {
        row[1] for row in connection.execute("PRAGMA table_info(folders)").fetchall()
    }
    message_columns = {
        row[1] for row in connection.execute("PRAGMA table_info(messages)").fetchall()
    }
    indexes = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'"
        ).fetchall()
    }
    user_version = connection.execute("PRAGMA user_version").fetchone()[0]
    connection.close()

    assert tables >= {"accounts", "folders", "messages", "jobs", "export_map", "settings"}
    assert {"parent_id", "uidvalidity", "remote_missing"} <= folder_columns
    assert {"remote_deleted", "remote_deleted_at", "local_id", "storage_path"} <= message_columns
    assert {
        "idx_folders_account",
        "idx_folders_parent",
        "idx_messages_remote_deleted",
        "idx_export_map_target",
    } <= indexes
    # Clean-install schema is created directly; no legacy migration versioning.
    assert user_version == 0
    assert database.check() is True
