from __future__ import annotations

from datetime import datetime, timezone

from app.maintenance import auto_purge_expired, auto_purge_jobs, purge_messages

from .conftest import add_local_message, create_account


def make_folder(repo, storage, account_id: int) -> int:
    return repo.upsert_folder(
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


def test_purge_remote_deleted_before_cutoff_removes_files_only(repo, storage, cipher):
    account_id = create_account(repo, storage, cipher)
    folder_id = make_folder(repo, storage, account_id)
    old_deleted = add_local_message(
        repo,
        storage,
        account_id,
        folder_id,
        uid=1,
        subject="Стара видалена на сервері",
        remote_deleted=True,
        remote_deleted_at="2024-01-01T00:00:00+00:00",
    )
    recent_deleted = add_local_message(
        repo,
        storage,
        account_id,
        folder_id,
        uid=2,
        subject="Нова видалена на сервері",
        remote_deleted=True,
        remote_deleted_at="2024-06-01T00:00:00+00:00",
    )
    active = add_local_message(
        repo, storage, account_id, folder_id, uid=3, subject="Активна"
    )

    old_path = storage.resolve(repo.get_message(account_id, old_deleted)["storage_path"])
    recent_path = storage.resolve(
        repo.get_message(account_id, recent_deleted)["storage_path"]
    )
    active_path = storage.resolve(repo.get_message(account_id, active)["storage_path"])
    assert old_path.exists() and recent_path.exists() and active_path.exists()

    result = purge_messages(
        repo,
        storage,
        account_id,
        remote_deleted_only=True,
        deleted_before=datetime(2024, 3, 1, tzinfo=timezone.utc),
    )

    assert result.messages == 1
    assert result.failed_files == 0
    assert not old_path.exists()
    assert recent_path.exists() and active_path.exists()
    assert repo.get_message(account_id, old_deleted) is None
    assert repo.get_message(account_id, recent_deleted) is not None
    assert repo.get_message(account_id, active) is not None
    assert repo.total_messages()[0] == 2


def test_purge_all_removes_every_local_message(repo, storage, cipher):
    account_id = create_account(repo, storage, cipher)
    folder_id = make_folder(repo, storage, account_id)
    for uid in range(1, 4):
        add_local_message(repo, storage, account_id, folder_id, uid=uid)
    assert repo.total_messages()[0] == 3

    result = purge_messages(repo, storage, account_id, remote_deleted_only=False)

    assert result.messages == 3
    assert repo.total_messages() == (0, 0)
    assert repo.account_message_stats(account_id)["message_count"] == 0


def test_auto_purge_uses_configured_days_and_skips_accounts(repo, storage, cipher):
    account_id = create_account(repo, storage, cipher)
    folder_id = make_folder(repo, storage, account_id)
    old = add_local_message(
        repo,
        storage,
        account_id,
        folder_id,
        uid=1,
        remote_deleted=True,
        remote_deleted_at="2024-05-01T00:00:00+00:00",
    )
    recent = add_local_message(
        repo,
        storage,
        account_id,
        folder_id,
        uid=2,
        remote_deleted=True,
        remote_deleted_at="2024-05-31T00:00:00+00:00",
    )
    now = datetime(2024, 6, 1, tzinfo=timezone.utc)

    skipped = auto_purge_expired(repo, storage, days=7, now=now, skip_account_ids=[account_id])
    assert skipped.messages == 0
    assert repo.get_message(account_id, old) is not None

    result = auto_purge_expired(repo, storage, days=7, now=now)
    assert result.messages == 1
    assert repo.get_message(account_id, old) is None
    assert repo.get_message(account_id, recent) is not None

    assert auto_purge_expired(repo, storage, days=0, now=now).messages == 0


def test_auto_purge_jobs_removes_old_finished_only(repo, storage, cipher):
    from .conftest import create_account

    account_id = create_account(repo, storage, cipher)
    now = datetime(2024, 6, 1, tzinfo=timezone.utc)
    old_done = repo.create_job(kind="sync", account_id=account_id)
    repo.finish_job(old_done["id"], "success", "ok")
    old_failed = repo.create_job(kind="sync", account_id=account_id)
    repo.finish_job(old_failed["id"], "error", "x", error="x")
    recent = repo.create_job(kind="export", account_id=account_id)
    repo.finish_job(recent["id"], "success", "ok")
    running = repo.create_job(kind="sync", account_id=account_id)
    repo.update_job(
        running["id"], {"status": "running", "started_at": now.isoformat()}
    )

    # Backdate old finished jobs.
    with repo.db.connect() as conn:
        conn.execute("UPDATE jobs SET finished_at=?, created_at=? WHERE id IN (?, ?)", ("2024-05-01T00:00:00+00:00", "2024-05-01T00:00:00+00:00", old_done["id"], old_failed["id"]))
        conn.execute("UPDATE jobs SET finished_at=?, created_at=? WHERE id=?", ("2024-05-30T00:00:00+00:00", "2024-05-30T00:00:00+00:00", recent["id"]))

    deleted = auto_purge_jobs(repo, days=7, now=now)
    assert deleted == 2
    remaining = {j["id"] for j in repo.list_jobs(50)}
    assert remaining == {recent["id"], running["id"]}
    assert auto_purge_jobs(repo, days=0, now=now) == 0
