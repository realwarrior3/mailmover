from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.repository import Repository
from app.security import CredentialCipher

from .conftest import add_local_message, create_account, raw_message


def test_account_crud_and_secret_storage(repo, storage, cipher):
    account_id = create_account(repo, storage, cipher)
    account = repo.get_account(account_id)
    assert account is not None
    assert account["name"] == "Test"
    assert account["password_enc"].startswith("v1:")
    assert cipher.decrypt(account["password_enc"]) == "secret"

    repo.update_account(account_id, {"name": "Renamed", "sync_interval_minutes": 30})
    updated = repo.get_account(account_id)
    assert updated["name"] == "Renamed"
    assert updated["sync_interval_minutes"] == 30

    repo.set_account_status(account_id, "ok", None, touch_sync=True)
    updated = repo.get_account(account_id)
    assert updated["status"] == "ok"
    assert updated["last_sync_at"]

    assert repo.count_accounts() == 1
    assert repo.find_account_by_email("TEST@example.com")["id"] == account_id
    repo.delete_account(account_id)
    assert repo.get_account(account_id) is None
    with pytest.raises(Exception):
        cipher.decrypt("v1:not-a-valid-token")


def test_folder_and_message_lifecycle(repo, storage, cipher):
    account_id = create_account(repo, storage, cipher)
    folder_id = repo.upsert_folder(
        account_id,
        remote_name="INBOX",
        name="INBOX",
        path_parts=["INBOX"],
        delimiter="/",
        flags=[],
        special_use=None,
        selectable=True,
        parent_id=None,
        storage_path=storage.folder_rel_path(account_id, ["INBOX"]),
    )
    repo.update_folder_sync_state(folder_id, 777)

    folder = repo.get_folder(account_id, "INBOX")
    assert folder["uidvalidity"] == 777
    assert folder["depth"] == 0
    assert repo.list_folders(account_id)[0]["remote_name"] == "INBOX"

    from app.mime import parse_message

    raw = raw_message()
    parsed = parse_message(raw, datetime(2024, 10, 1, tzinfo=timezone.utc))
    storage_rel = storage.write_message(
        account_id,
        ["INBOX"],
        "local-1",
        raw,
        {"flags": [], "sha256": parsed.sha256},
    )
    message_id = repo.insert_message(
        {
            "local_id": "local-1",
            "account_id": account_id,
            "folder_id": folder_id,
            "uid": 10,
            "uidvalidity": 777,
            "message_id": parsed.message_id,
            "subject": parsed.subject,
            "from_addr": parsed.from_addr,
            "to_addr": parsed.to_addr,
            "cc_addr": parsed.cc_addr,
            "date_utc": parsed.date_utc,
            "internal_date": parsed.internal_date,
            "size": parsed.size,
            "flags": ["\\Seen"],
            "sha256": parsed.sha256,
            "storage_path": storage_rel,
        }
    )

    message = repo.get_message(account_id, message_id)
    assert message["subject"] == "Test subject"
    assert message["folder_path_parts"] == ["INBOX"]
    assert message["flags"] == ["\\Seen"]
    assert message["remote_deleted"] is False

    assert repo.get_message_by_uid(folder_id, 777, 10)["id"] == message_id
    messages, total = repo.list_messages(account_id, query="Test")
    assert total == 1 and messages[0]["id"] == message_id
    messages, total = repo.list_messages(account_id, query="no-match")
    assert total == 0

    repo.update_message_flags(message_id, ["\\Seen", "\\Flagged"])
    repo.set_message_remote_deleted(message_id, True)
    message = repo.get_message(account_id, message_id)
    assert message["flags"] == ["\\Seen", "\\Flagged"]
    assert message["remote_deleted"] is True

    counts = repo.folder_counts(account_id)
    assert counts[folder_id]["message_count"] == 1
    assert counts[folder_id]["deleted_count"] == 1

    repo.mark_folder_missing(folder_id)
    assert repo.list_folders(account_id) == []
    assert len(repo.list_folders(account_id, include_missing=True)) == 1

    assert repo.total_messages()[0] == 1
    stats = repo.dashboard_stats()
    assert stats["accounts"] == 1
    assert stats["messages"] == 1
    assert stats["folders"] == 0


def test_export_map_is_idempotent(repo, storage, cipher):
    account_id = create_account(repo, storage, cipher)
    other_id = create_account(repo, storage, cipher, name="Other", email="other@example.com")
    folder_id = repo.upsert_folder(
        account_id,
        remote_name="INBOX",
        name="INBOX",
        path_parts=["INBOX"],
        delimiter="/",
        flags=[],
        special_use=None,
        selectable=True,
        parent_id=None,
        storage_path=storage.folder_rel_path(account_id, ["INBOX"]),
    )
    message_id = repo.insert_message(
        {
            "account_id": account_id,
            "folder_id": folder_id,
            "uid": 1,
            "uidvalidity": 1,
            "sha256": "deadbeef",
            "storage_path": "accounts/1/mail/INBOX/x.eml",
        }
    )
    assert repo.export_exists(message_id, other_id, "INBOX") is False
    repo.record_export(message_id, other_id, "INBOX", 5, 9, "ok")
    repo.record_export(message_id, other_id, "INBOX", 6, 9, "ok2")
    assert repo.export_exists(message_id, other_id, "INBOX") is True
    assert repo.count_exported(other_id) == 1


def test_jobs_lifecycle(repo):
    job = repo.create_job("sync", account_id=None, details={"trigger": "manual"})
    assert job["status"] == "queued"
    assert job["details"] == {"trigger": "manual"}
    repo.start_job(job["id"])
    repo.add_job_total(job["id"], 10)
    repo.advance_job_progress(job["id"], 4, "working")
    job = repo.get_job(job["id"])
    assert job["status"] == "running"
    assert job["progress_total"] == 10
    assert job["progress_done"] == 4
    assert job["progress_percent"] == 40
    assert job["message"] == "working"

    repo.append_job_log(job["id"], "line one")
    repo.request_cancel(job["id"])
    assert repo.is_cancel_requested(job["id"]) is True
    repo.finish_job(job["id"], "cancelled", "done", error="reason")
    job = repo.get_job(job["id"])
    assert job["status"] == "cancelled"
    assert "line one" in job["log"]
    assert "ERROR: reason" in job["log"]

    assert repo.count_jobs() == 1
    assert repo.list_jobs(10)[0]["id"] == job["id"]

    queued = repo.create_job("export")
    assert repo.mark_interrupted_jobs() == 1
    assert repo.get_job(queued["id"])["status"] == "error"


def test_accounts_due_for_sync(repo, storage, cipher):
    account_id = create_account(repo, storage, cipher)
    assert repo.accounts_due_for_sync() == []
    repo.update_account(account_id, {"sync_interval_minutes": 5})
    assert [a["id"] for a in repo.accounts_due_for_sync()] == [account_id]
    repo.set_account_status(account_id, "ok", touch_sync=True)
    assert repo.accounts_due_for_sync() == []


def test_list_messages_query_escapes_wildcards(repo, storage, cipher):
    account_id = create_account(repo, storage, cipher)
    folder_id = repo.upsert_folder(
        account_id,
        remote_name="INBOX",
        name="INBOX",
        path_parts=["INBOX"],
        delimiter="/",
        flags=[],
        special_use=None,
        selectable=True,
        parent_id=None,
        storage_path=storage.folder_rel_path(account_id, ["INBOX"]),
    )
    for uid, subject in enumerate(["100% готово", "100 готово", "a_b", "axb"], start=1):
        repo.insert_message(
            {
                "account_id": account_id,
                "folder_id": folder_id,
                "uid": uid,
                "uidvalidity": 1,
                "subject": subject,
                "sha256": f"hash-{uid}",
                "storage_path": f"accounts/{account_id}/mail/INBOX/{uid}.eml",
            }
        )

    def subjects(query: str) -> list[str]:
        messages, total = repo.list_messages(account_id, query=query)
        assert total == len(messages)
        return sorted(message["subject"] for message in messages)

    assert subjects("100%") == ["100% готово"]
    assert subjects("a_b") == ["a_b"]
    assert subjects("100") == ["100 готово", "100% готово"]


def test_runtime_settings_defaults_and_update(repo):
    assert repo.get_settings() == {
        "timezone": "system",
        "auto_purge_days": "30",
        "job_log_retention_days": "30",
        "last_vacuum_at": "",
    }
    assert repo.get_setting("timezone") == "system"
    assert repo.get_setting("unknown", "fallback") == "fallback"

    repo.update_settings({"timezone": "UTC", "auto_purge_days": 7, "job_log_retention_days": 14, "ignored": "x"})
    assert repo.get_settings() == {
        "timezone": "UTC",
        "auto_purge_days": "7",
        "job_log_retention_days": "14",
        "last_vacuum_at": "",
    }
    assert repo.get_setting("auto_purge_days") == "7"


def test_remote_deleted_timestamp_is_set_and_cleared(repo, storage, cipher):
    account_id = create_account(repo, storage, cipher)
    folder_id = repo.upsert_folder(
        account_id,
        remote_name="INBOX",
        name="INBOX",
        path_parts=["INBOX"],
        delimiter="/",
        flags=[],
        special_use=None,
        selectable=True,
        parent_id=None,
        storage_path=storage.folder_rel_path(account_id, ["INBOX"]),
    )
    message_id = add_local_message(
        repo, storage, account_id, folder_id, uid=1, subject="Timestamp"
    )

    message = repo.get_message(account_id, message_id)
    assert message["remote_deleted_at"] is None

    repo.set_message_remote_deleted(message_id, True)
    message = repo.get_message(account_id, message_id)
    assert message["remote_deleted"] is True
    assert message["remote_deleted_at"]

    first_timestamp = message["remote_deleted_at"]
    repo.set_message_remote_deleted(message_id, True)
    assert repo.get_message(account_id, message_id)["remote_deleted_at"] == first_timestamp

    repo.set_message_remote_deleted(message_id, False)
    message = repo.get_message(account_id, message_id)
    assert message["remote_deleted"] is False
    assert message["remote_deleted_at"] is None
