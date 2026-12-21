from __future__ import annotations

from datetime import timedelta

from app import worker
from app.jobs import JobManager
from app.repository import Repository
from app.storage import Storage
from app.utils import utcnow

from .conftest import create_account


def test_worker_test_job_finalizes_job_and_account(
    monkeypatch, repo: Repository, settings, cipher, storage: Storage
):
    account_id = create_account(repo, storage, cipher)
    job = repo.create_job("test", account_id=account_id, details={"trigger": "manual"})
    monkeypatch.setattr(worker, "_build_context", lambda: (settings, repo, storage, cipher))
    monkeypatch.setattr(
        worker,
        "test_connection",
        lambda account, password, settings: {"folder_count": 3},
    )

    assert worker.run_job(str(job["id"])) == 0

    finished = repo.get_job(str(job["id"]))
    assert finished is not None
    assert finished["status"] == "success"
    assert "Папок: 3" in (finished["message"] or "")
    assert finished["details"]["result"] == {"folder_count": 3}
    assert finished["details"]["worker_pid"] > 0
    assert finished["details"]["last_heartbeat_at"]

    account = repo.get_account(account_id)
    assert account is not None
    assert account["status"] == "ok"


def test_worker_cancel_before_start_marks_cancelled(
    monkeypatch, repo: Repository, settings, cipher, storage: Storage
):
    account_id = create_account(repo, storage, cipher)
    job = repo.create_job("test", account_id=account_id, details={"trigger": "manual"})
    repo.request_cancel(str(job["id"]))

    monkeypatch.setattr(worker, "_build_context", lambda: (settings, repo, storage, cipher))

    def _must_not_connect(*args, **kwargs):
        raise AssertionError("must not connect")

    monkeypatch.setattr(worker, "test_connection", _must_not_connect)

    assert worker.run_job(str(job["id"])) == 0
    finished = repo.get_job(str(job["id"]))
    assert finished is not None
    assert finished["status"] == "cancelled"
    assert repo.get_account(account_id)["status"] == "error"


def test_worker_sync_uses_service_and_returns_job_status(
    monkeypatch, repo: Repository, settings, cipher, storage: Storage
):
    account_id = create_account(repo, storage, cipher)
    job = repo.create_job("sync", account_id=account_id, details={"trigger": "manual"})
    calls: list[tuple[int, str]] = []

    class FakeSyncService:
        def __init__(self, *args, **kwargs):
            pass

        def sync_account(self, account_id: int, job_id: str):
            calls.append((account_id, job_id))
            repo.finish_job(job_id, "success", "Готово")

    monkeypatch.setattr(worker, "_build_context", lambda: (settings, repo, storage, cipher))
    monkeypatch.setattr(worker, "SyncService", FakeSyncService)

    assert worker.run_job(str(job["id"])) == 0
    assert calls == [(account_id, str(job["id"]))]
    finished = repo.get_job(str(job["id"]))
    assert finished is not None
    assert finished["status"] == "success"
    assert finished["details"]["last_heartbeat_at"]


def test_worker_export_restores_selection_from_details(
    monkeypatch, repo: Repository, settings, cipher, storage: Storage
):
    source_id = create_account(repo, storage, cipher, name="A", email="a@example.com")
    target_id = create_account(repo, storage, cipher, name="B", email="b@example.com")
    job = repo.create_job(
        "export",
        account_id=source_id,
        target_account_id=target_id,
        details={
            "folder_ids": [4, 2],
            "message_ids": [9],
            "target_prefix": "Imported",
            "include_deleted": True,
            "force": True,
        },
    )
    captured: dict = {}

    class FakeExportService:
        def __init__(self, *args, **kwargs):
            pass

        def export_messages(self, source, target, job_id, **kwargs):
            captured.update(source=source, target=target, job_id=job_id, **kwargs)
            repo.finish_job(job_id, "success", "Готово")

    monkeypatch.setattr(worker, "_build_context", lambda: (settings, repo, storage, cipher))
    monkeypatch.setattr(worker, "ExportService", FakeExportService)

    assert worker.run_job(str(job["id"])) == 0
    assert captured["source"] == source_id
    assert captured["target"] == target_id
    assert captured["folder_ids"] == [4, 2]
    assert captured["message_ids"] == [9]
    assert captured["target_prefix"] == "Imported"
    assert captured["include_deleted"] is True
    assert captured["force"] is True


def test_claim_job_is_atomic_and_cancel_wins(repo: Repository):
    job = repo.create_job("sync")
    assert repo.claim_job(str(job["id"])) == "claimed"
    assert repo.claim_job(str(job["id"])) == "skip"

    cancelled_job = repo.create_job("test")
    repo.request_cancel(str(cancelled_job["id"]))
    assert repo.claim_job(str(cancelled_job["id"])) == "cancelled"
    assert repo.get_job(str(cancelled_job["id"]))["status"] == "cancelled"


class FakeProcess:
    def __init__(self, pid: int = 424242):
        self.pid = pid
        self._exit_code: int | None = None

    def poll(self) -> int | None:
        return self._exit_code

    def wait(self, timeout: float | None = None) -> int | None:
        return self._exit_code

    def send_signal(self, sig: int) -> None:
        self._exit_code = -int(sig)

    def terminate(self) -> None:
        self._exit_code = -15

    def kill(self) -> None:
        self._exit_code = -9


class FakeManager(JobManager):
    def __init__(self, settings, repo, storage, cipher):
        super().__init__(settings, repo, storage, cipher)
        self.fake_procs: list[FakeProcess] = []

    def _spawn_worker(self, job_id: str):  # type: ignore[override]
        proc = FakeProcess()
        self.fake_procs.append(proc)
        return proc


def test_watchdog_finalizes_worker_that_exceeded_deadline(repo, settings, cipher, storage):
    manager = FakeManager(settings, repo, storage, cipher)
    try:
        account_id = create_account(repo, storage, cipher)
        job_id = manager.start_test(account_id)
        assert job_id

        managed = manager._processes[job_id]
        managed.deadline = utcnow() - timedelta(seconds=1)
        manager._watchdog_pass()

        job = repo.get_job(job_id)
        assert job is not None
        assert job["status"] == "error"
        assert "таймаут" in (job["message"] or "").lower()
        assert job["details"]["stop_reason"] == "terminated_timeout"
        assert not manager.is_check_running(account_id)
    finally:
        manager.shutdown()


def test_cancel_grace_period_finalizes_as_cancelled(repo, settings, cipher, storage):
    manager = FakeManager(settings, repo, storage, cipher)
    try:
        account_id = create_account(repo, storage, cipher)
        job_id = manager.start_test(account_id)
        assert job_id

        manager.cancel(job_id)
        assert repo.is_cancel_requested(job_id)
        managed = manager._processes[job_id]
        managed.kill_at = utcnow() - timedelta(seconds=1)
        manager._watchdog_pass()

        job = repo.get_job(job_id)
        assert job is not None
        assert job["status"] == "cancelled"
        assert "Скасовано" in (job["message"] or "")
        assert not manager.is_check_running(account_id)
    finally:
        manager.shutdown()
