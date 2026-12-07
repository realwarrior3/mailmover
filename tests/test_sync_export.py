from __future__ import annotations

import json
from datetime import datetime, timezone

from app.export_service import parse_append_response
from app.mime import parse_message
from app.sync_service import SyncService
from app.export_service import ExportService

from .conftest import (
    INTERNAL_DATE,
    FakeIMAP,
    FakeTargetIMAP,
    create_account,
    factory_for,
    raw_message,
)


def build_sync(settings, repo, storage, cipher, client):
    calls = []
    service = SyncService(repo, storage, cipher, settings, factory_for(client, calls))
    return service, calls


def build_export(settings, repo, storage, cipher, client):
    calls = []
    service = ExportService(repo, storage, cipher, settings, factory_for(client, calls))
    return service, calls


def make_source_messages():
    message_one = raw_message(
        subject="Перший лист",
        body="Один",
        message_id="<one@example.com>",
    )
    message_two = raw_message(
        subject="Другий лист",
        body="Два",
        message_id="<two@example.com>",
    )
    return {
        "INBOX": {
            1: {
                "raw": message_one,
                "flags": [b"\\Seen"],
                "internal_date": INTERNAL_DATE,
            },
            2: {
                "raw": message_two,
                "flags": [b"\\Seen", b"\\Flagged"],
                "internal_date": datetime(2024, 10, 2, 9, 0, tzinfo=timezone.utc),
            },
        },
        "Archive/2024": {
            7: {
                "raw": raw_message(
                    subject="Архівний",
                    body="Архів",
                    message_id="<archive@example.com>",
                ),
                "flags": [],
                "internal_date": datetime(2024, 9, 1, tzinfo=timezone.utc),
            }
        },
    }


def folder_list():
    return [
        ([b"\\HasNoChildren"], b"/", b"INBOX"),
        # Parent is intentionally missing to exercise virtual folder creation.
        ([b"\\HasNoChildren"], b"/", b"Archive/2024"),
    ]


def sync_once(settings, repo, storage, cipher, client):
    account_id = create_account(repo, storage, cipher)
    service, calls = build_sync(settings, repo, storage, cipher, client)
    job = repo.create_job("sync", account_id=account_id)
    stats = service.sync_account(account_id, job["id"])
    return account_id, job["id"], stats, calls


def test_sync_creates_folders_messages_and_preserves_metadata(settings, repo, storage, cipher):
    client = FakeIMAP(folder_list(), make_source_messages())
    account_id, job_id, stats, calls = sync_once(settings, repo, storage, cipher, client)

    assert stats.status == "success"
    assert stats.messages_new == 3
    assert calls and calls[0][1] == "secret"

    folders = {folder["remote_name"]: folder for folder in repo.list_folders(account_id)}
    assert set(folders) == {"INBOX", "Archive", "Archive/2024"}
    assert folders["Archive"]["selectable"] is False
    assert folders["Archive/2024"]["parent_id"] == folders["Archive"]["id"]
    assert folders["Archive/2024"]["uidvalidity"] == 111

    messages, total = repo.list_messages(account_id)
    assert total == 3
    by_subject = {message["subject"]: message for message in messages}
    first = by_subject["Перший лист"]
    assert first["flags"] == ["\\Seen"]
    assert first["internal_date"] == "2024-10-01T12:30:00+00:00"
    assert first["folder_remote_name"] == "INBOX"

    eml = storage.read_message(first["storage_path"])
    assert b"Subject:" in eml
    sidecar = json.loads(storage.sidecar_path(first["storage_path"]).read_text(encoding="utf-8"))
    assert sidecar["source"]["uid"] == 1
    assert sidecar["source"]["uidvalidity"] == 111
    assert sidecar["sha256"] == first["sha256"]

    job = repo.get_job(job_id)
    assert job["status"] == "success"
    assert job["progress_total"] == 3
    assert job["progress_done"] == 3
    account = repo.get_account(account_id)
    assert account["status"] == "ok"
    assert account["last_sync_at"]


def test_sync_is_idempotent_and_detects_flag_changes_and_deletions(
    settings, repo, storage, cipher
):
    messages = make_source_messages()
    client = FakeIMAP(folder_list(), messages)
    account_id, _job_id, stats, _calls = sync_once(settings, repo, storage, cipher, client)
    assert stats.messages_new == 3

    # Nothing changed: a second run must not duplicate anything.
    service, _calls2 = build_sync(settings, repo, storage, cipher, client)
    job = repo.create_job("sync", account_id=account_id)
    stats = service.sync_account(account_id, job["id"])
    assert stats.messages_new == 0
    assert repo.list_messages(account_id)[1] == 3

    # Change a flag and remove one message on the server.
    messages["INBOX"][1]["flags"] = [b"\\Seen", b"\\Answered"]
    del messages["INBOX"][2]
    service, _calls3 = build_sync(settings, repo, storage, cipher, client)
    job = repo.create_job("sync", account_id=account_id)
    stats = service.sync_account(account_id, job["id"])
    assert stats.messages_updated >= 1
    assert stats.messages_deleted == 1

    rows = {message["subject"]: message for message in repo.list_messages(account_id)[0]}
    assert rows["Перший лист"]["flags"] == ["\\Seen", "\\Answered"]
    assert rows["Другий лист"]["remote_deleted"] is True
    assert repo.list_messages(account_id)[1] == 3


def test_sync_reconciles_by_content_when_uidvalidity_changes(settings, repo, storage, cipher):
    messages = make_source_messages()
    client = FakeIMAP(folder_list(), messages)
    account_id, _job_id, _stats, _calls = sync_once(settings, repo, storage, cipher, client)

    # Simulate a server-side UIDVALIDITY reset with new UIDs but same bodies.
    messages["INBOX"] = {
        101: messages["INBOX"][1],
        102: messages["INBOX"][2],
    }
    client._uidvalidities["INBOX"] = 222
    service, _calls2 = build_sync(settings, repo, storage, cipher, client)
    job = repo.create_job("sync", account_id=account_id)
    stats = service.sync_account(account_id, job["id"])

    assert stats.messages_new == 0
    assert repo.list_messages(account_id)[1] == 3
    rows = {message["subject"]: message for message in repo.list_messages(account_id)[0]}
    assert rows["Перший лист"]["uid"] in {101, 102}
    assert rows["Перший лист"]["uidvalidity"] == 222
    inbox = next(
        folder
        for folder in repo.list_folders(account_id)
        if folder["remote_name"] == "INBOX"
    )
    assert inbox["uidvalidity"] == 222


def test_export_preserves_folders_flags_dates_and_is_idempotent(
    settings, repo, storage, cipher
):
    source_client = FakeIMAP(folder_list(), make_source_messages())
    account_id, _job_id, _stats, _calls = sync_once(
        settings, repo, storage, cipher, source_client
    )
    target_id = create_account(
        repo, storage, cipher, name="Target", email="target@example.com"
    )

    target_client = FakeTargetIMAP(
        [([b"\\HasNoChildren"], b"/", b"INBOX")],
        {"INBOX": {}},
    )
    service, _target_calls = build_export(
        settings, repo, storage, cipher, target_client
    )
    job = repo.create_job("export", account_id=account_id, target_account_id=target_id)
    stats = service.export_messages(account_id, target_id, job["id"])

    assert stats.status == "success"
    assert stats.exported == 3
    assert set(target_client.created) == {"Archive", "Archive/2024"}
    assert len(target_client.appended) == 3

    by_folder = {}
    for item in target_client.appended:
        by_folder.setdefault(item["folder"], []).append(item)
    assert set(by_folder) == {"INBOX", "Archive/2024"}
    assert all(item["msg_time"].tzinfo is not None for item in target_client.appended)
    assert any("\\Flagged" in item["flags"] for item in by_folder["INBOX"])

    job = repo.get_job(job["id"])
    assert job["status"] == "success"
    assert job["progress_done"] == 3

    # Second run must skip everything that was already exported.
    target_client.appended.clear()
    service, _calls2 = build_export(settings, repo, storage, cipher, target_client)
    job2 = repo.create_job("export", account_id=account_id, target_account_id=target_id)
    stats = service.export_messages(account_id, target_id, job2["id"])
    assert stats.exported == 0
    assert stats.skipped == 3
    assert target_client.appended == []


def test_export_target_prefix_and_include_deleted(settings, repo, storage, cipher):
    source_client = FakeIMAP(folder_list(), make_source_messages())
    account_id, *_ = sync_once(settings, repo, storage, cipher, source_client)
    # Mark one message as \Deleted locally.
    message = repo.list_messages(account_id)[0][0]
    repo.update_message_flags(message["id"], ["\\Deleted"])

    target_id = create_account(
        repo, storage, cipher, name="Target2", email="target2@example.com"
    )
    target_client = FakeTargetIMAP(
        [([b"\\HasNoChildren"], b".", b"INBOX")],
        {"INBOX": {}},
    )
    service, _calls = build_export(settings, repo, storage, cipher, target_client)
    job = repo.create_job("export", account_id=account_id, target_account_id=target_id)
    stats = service.export_messages(
        account_id,
        target_id,
        job["id"],
        target_prefix="Imported",
        include_deleted=True,
    )
    assert stats.exported == 3
    assert any(item["folder"] == "Imported.INBOX" for item in target_client.appended)
    assert any(
        item["folder"] == "Imported.Archive.2024" for item in target_client.appended
    )
    assert sum("\\Deleted" in item["flags"] for item in target_client.appended) == 1


def test_parse_append_response():
    assert parse_append_response(b"[APPENDUID 123 456]") == (456, 123)
    assert parse_append_response("no uid") == (None, None)
