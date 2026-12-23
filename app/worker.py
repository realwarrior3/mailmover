from __future__ import annotations

import argparse
import os
import sys
import threading
import traceback
from typing import Any

from .config import Settings
from .db import Database
from .export_service import ExportService
from .imap_conn import imap_session, test_connection
from .repository import Repository
from .security import CredentialCipher
from .storage import Storage
from .sync_service import SyncService
from .sync_utils import friendly_imap_error
from .utils import iso_now


class _Heartbeat:
    """Write liveness into ``jobs.details`` without changing the DB schema."""

    def __init__(self, repo: Repository, job_id: str, interval_seconds: int):
        self.repo = repo
        self.job_id = job_id
        self.interval = max(1, int(interval_seconds))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._write()
        self._thread = threading.Thread(
            target=self._loop,
            name=f"mailmover-heartbeat-{self.job_id[:8]}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1)

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            self._write()

    def _write(self) -> None:
        try:
            self.repo.merge_job_details(
                self.job_id, {"last_heartbeat_at": iso_now()}
            )
        except Exception:
            pass


def _log(repo: Repository, job_id: str, line: str) -> None:
    try:
        repo.append_job_log(job_id, line)
    except Exception:
        pass


def _fail_job(repo: Repository, job_id: str, message: str, *, error: str | None = None) -> None:
    try:
        repo.finish_job(job_id, "error", message, error=error or message)
    except Exception:
        pass


def _finish_cancelled(repo: Repository, job_id: str, message: str) -> None:
    try:
        repo.finish_job(job_id, "cancelled", message)
    except Exception:
        pass


def _set_account_status(
    repo: Repository, account_id: int | None, status: str, message: str | None
) -> None:
    if account_id is None:
        return
    try:
        repo.set_account_status(int(account_id), status, message)
    except Exception:
        pass


def _build_context() -> tuple[Settings, Repository, Storage, CredentialCipher]:
    settings = Settings.from_env()
    db = Database(settings.db_path)
    db.initialize()
    repo = Repository(db)
    storage = Storage(settings.data_dir)
    cipher = CredentialCipher(settings.secret_key)
    return settings, repo, storage, cipher


def _run_test(
    repo: Repository,
    settings: Settings,
    cipher: CredentialCipher,
    job: dict[str, Any],
) -> int:
    job_id = str(job["id"])
    account_id = job.get("account_id")
    if not account_id:
        _fail_job(repo, job_id, "Для перевірки не вказано акаунт")
        return 1

    account = repo.get_account(int(account_id))
    if not account:
        _fail_job(repo, job_id, "Акаунт не знайдено")
        return 1

    cancel_message = "Перевірку з'єднання скасовано"
    if repo.is_cancel_requested(job_id):
        _finish_cancelled(repo, job_id, cancel_message)
        _set_account_status(repo, int(account_id), "error", cancel_message)
        return 0

    repo.merge_job_details(job_id, {"worker_pid": os.getpid()})
    repo.update_job(job_id, {"message": "Перевірка з'єднання..."})
    _log(
        repo,
        job_id,
        f"Перевірка з'єднання: {account['name']} <{account.get('email', '')}>",
    )
    _log(
        repo,
        job_id,
        f"Сервер {account['host']}:{account['port']}, режим {account['ssl_mode']}, "
        f"перевірка TLS: {'так' if account['verify_tls'] else 'ні'}",
    )
    _set_account_status(repo, int(account_id), "checking", None)

    try:
        password = cipher.decrypt(account["password_enc"])
        info = test_connection(account, password, settings)
        if repo.is_cancel_requested(job_id):
            _finish_cancelled(repo, job_id, cancel_message)
            _set_account_status(repo, int(account_id), "error", cancel_message)
            return 0
        folder_count = info.get("folder_count")
        message = (
            f"З'єднання OK. Папок: {folder_count}"
            if folder_count is not None
            else "З'єднання OK"
        )
        repo.merge_job_details(job_id, {"result": info, "completed_at": iso_now()})
        _log(repo, job_id, message)
        repo.finish_job(job_id, "success", message)
        _set_account_status(repo, int(account_id), "ok", None)
        return 0
    except Exception as exc:
        if repo.is_cancel_requested(job_id):
            _finish_cancelled(repo, job_id, cancel_message)
            _set_account_status(repo, int(account_id), "error", cancel_message)
            return 0
        message = friendly_imap_error(exc)
        _log(repo, job_id, traceback.format_exc())
        _fail_job(repo, job_id, message, error=message)
        _set_account_status(repo, int(account_id), "error", message)
        return 1


def _run_sync(
    repo: Repository,
    settings: Settings,
    storage: Storage,
    cipher: CredentialCipher,
    job: dict[str, Any],
) -> int:
    account_id = job.get("account_id")
    if not account_id:
        _fail_job(repo, str(job["id"]), "Для синхронізації не вказано акаунт")
        return 1
    service = SyncService(repo, storage, cipher, settings, imap_session)
    service.sync_account(int(account_id), str(job["id"]))
    return _worker_exit_code(repo, str(job["id"]))


def _run_export(
    repo: Repository,
    settings: Settings,
    storage: Storage,
    cipher: CredentialCipher,
    job: dict[str, Any],
) -> int:
    source_id = job.get("account_id")
    target_id = job.get("target_account_id")
    if not source_id or not target_id:
        _fail_job(repo, str(job["id"]), "Для експорту не вказано акаунти")
        return 1

    details = job.get("details") or {}
    folder_ids = details.get("folder_ids")
    message_ids = details.get("message_ids")
    service = ExportService(repo, storage, cipher, settings, imap_session)
    service.export_messages(
        int(source_id),
        int(target_id),
        str(job["id"]),
        folder_ids=folder_ids or None,
        message_ids=message_ids or None,
        target_prefix=str(details.get("target_prefix") or ""),
        include_deleted=bool(details.get("include_deleted")),
        force=bool(details.get("force")),
        only_missing=bool(details.get("only_missing")),
    )
    return _worker_exit_code(repo, str(job["id"]))


def _worker_exit_code(repo: Repository, job_id: str) -> int:
    job = repo.get_job(job_id)
    status = str(job.get("status") if job else "error")
    if status in {"success", "partial", "cancelled"}:
        return 0
    if status in {"queued", "running"}:
        _fail_job(repo, job_id, "Worker завершився без фінального статусу")
    return 1


def run_job(job_id: str) -> int:
    settings, repo, storage, cipher = _build_context()
    job = repo.get_job(job_id)
    if not job:
        print(f"[mailmover-worker] job not found: {job_id}", file=sys.stderr)
        return 2

    claim = repo.claim_job(job_id)
    if claim == "missing":
        print(f"[mailmover-worker] job not found: {job_id}", file=sys.stderr)
        return 2
    if claim == "cancelled":
        message = "Скасовано до запуску"
        if str(job.get("kind")) in {"test", "sync"}:
            _set_account_status(repo, job.get("account_id"), "error", message)
        return 0
    if claim == "skip":
        return 0

    kind = str(job.get("kind") or "")
    account_id = job.get("account_id")
    heartbeat = _Heartbeat(repo, job_id, settings.heartbeat_interval_seconds)
    heartbeat.start()
    try:
        repo.merge_job_details(
            job_id,
            {
                "worker_pid": os.getpid(),
                "worker_host": os.uname().nodename if hasattr(os, "uname") else "",
            },
        )
        _log(repo, job_id, f"Worker запущено (PID {os.getpid()}), тип: {kind}")

        if kind == "test":
            return _run_test(repo, settings, cipher, job)
        if kind == "sync":
            return _run_sync(repo, settings, storage, cipher, job)
        if kind == "export":
            return _run_export(repo, settings, storage, cipher, job)
        _fail_job(repo, job_id, f"Невідомий тип завдання: {kind}")
        return 1
    except KeyboardInterrupt:
        _fail_job(repo, job_id, "Worker перервано")
        _set_account_status(repo, account_id, "error", "Worker перервано")
        return 130
    except Exception as exc:
        _log(repo, job_id, traceback.format_exc())
        message = friendly_imap_error(exc)
        _fail_job(repo, job_id, message, error=str(exc))
        if kind in {"test", "sync"}:
            _set_account_status(repo, account_id, "error", message)
        return 1
    finally:
        heartbeat.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MailMover job worker")
    parser.add_argument("--job-id", required=True, help="Job ID to execute")
    args = parser.parse_args(argv)
    return run_job(args.job_id)


if __name__ == "__main__":
    raise SystemExit(main())
