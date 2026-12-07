from __future__ import annotations

import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Iterable

from .config import Settings
from .export_service import ExportService
from .imap_conn import imap_session
from .repository import Repository
from .security import CredentialCipher
from .storage import Storage
from .sync_service import SyncService


class JobManager:
    """Small in-process worker pool.

    The application is designed to run as a single Uvicorn worker.  If you
    need multiple app instances, move jobs to a real queue (Celery/RQ) first.
    """

    def __init__(
        self,
        settings: Settings,
        repo: Repository,
        storage: Storage,
        cipher: CredentialCipher,
        client_factory=imap_session,
    ):
        self.settings = settings
        self.repo = repo
        self.storage = storage
        self.cipher = cipher
        self.client_factory = client_factory
        self.executor = ThreadPoolExecutor(
            max_workers=settings.job_workers,
            thread_name_prefix="mailmover-job",
        )
        self._lock = threading.Lock()
        self._running_sync: set[int] = set()
        self._running_exports: set[tuple[int, int]] = set()
        self._stop = threading.Event()
        self._scheduler_thread: threading.Thread | None = None
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        interrupted = self.repo.mark_interrupted_jobs()
        if interrupted:
            # Visible in the process log; individual jobs also keep a log.
            print(f"[mailmover] Позначено перерваними фонових завдань: {interrupted}")
        if self.settings.scheduler_enabled:
            self._scheduler_thread = threading.Thread(
                target=self._scheduler_loop,
                name="mailmover-scheduler",
                daemon=True,
            )
            self._scheduler_thread.start()

    def shutdown(self) -> None:
        self._stop.set()
        self.executor.shutdown(wait=False, cancel_futures=True)
        if self._scheduler_thread and self._scheduler_thread.is_alive():
            self._scheduler_thread.join(timeout=2)

    def is_sync_running(self, account_id: int) -> bool:
        with self._lock:
            return int(account_id) in self._running_sync

    def is_export_running(self, account_id: int) -> bool:
        account_id = int(account_id)
        with self._lock:
            return any(account_id in pair for pair in self._running_exports)

    def start_sync(self, account_id: int, trigger: str = "manual") -> str | None:
        account = self.repo.get_account(account_id)
        if not account:
            return None
        with self._lock:
            if account_id in self._running_sync:
                return None
            self._running_sync.add(account_id)
        try:
            job = self.repo.create_job(
                "sync",
                account_id=account_id,
                details={"trigger": trigger, "account_name": account["name"]},
            )
        except Exception:
            with self._lock:
                self._running_sync.discard(account_id)
            raise
        try:
            self.executor.submit(self._run_sync, job["id"], account_id)
        except Exception as exc:
            with self._lock:
                self._running_sync.discard(account_id)
            self.repo.finish_job(
                job["id"], "error", "Не вдалося запустити фонове завдання", error=str(exc)
            )
            return None
        return str(job["id"])

    def start_export(
        self,
        source_account_id: int,
        target_account_id: int,
        *,
        folder_ids: Iterable[int] | None = None,
        message_ids: Iterable[int] | None = None,
        target_prefix: str = "",
        include_deleted: bool = False,
        force: bool = False,
    ) -> str | None:
        source = self.repo.get_account(source_account_id)
        target = self.repo.get_account(target_account_id)
        if not source or not target or source_account_id == target_account_id:
            return None
        key = (int(source_account_id), int(target_account_id))
        with self._lock:
            if key in self._running_exports:
                return None
            self._running_exports.add(key)
        folder_list = sorted({int(value) for value in (folder_ids or [])})
        message_list = sorted({int(value) for value in (message_ids or [])})
        details: dict[str, Any] = {
            "source_name": source["name"],
            "target_name": target["name"],
            "target_prefix": target_prefix,
            "folder_ids": folder_list,
            "message_count": len(message_list),
            "include_deleted": bool(include_deleted),
            "force": bool(force),
        }
        try:
            job = self.repo.create_job(
                "export",
                account_id=source_account_id,
                target_account_id=target_account_id,
                details=details,
            )
        except Exception:
            with self._lock:
                self._running_exports.discard(key)
            raise
        try:
            self.executor.submit(
                self._run_export,
                job["id"],
                source_account_id,
                target_account_id,
                folder_list,
                message_list,
                target_prefix,
                include_deleted,
                force,
            )
        except Exception as exc:
            with self._lock:
                self._running_exports.discard(key)
            self.repo.finish_job(
                job["id"], "error", "Не вдалося запустити фонове завдання", error=str(exc)
            )
            return None
        return str(job["id"])

    def cancel(self, job_id: str) -> None:
        job = self.repo.get_job(job_id)
        if not job:
            return
        self.repo.request_cancel(job_id)
        if job["status"] == "queued":
            self.repo.finish_job(job_id, "cancelled", "Скасовано до запуску")
            if job["account_id"]:
                with self._lock:
                    self._running_sync.discard(int(job["account_id"]))
            if job["kind"] == "export" and job.get("target_account_id"):
                with self._lock:
                    self._running_exports.discard(
                        (int(job["account_id"]), int(job["target_account_id"]))
                    )

    def _run_sync(self, job_id: str, account_id: int) -> None:
        try:
            job = self.repo.get_job(job_id)
            if not job or job["status"] not in {"queued", "running"}:
                return
            service = SyncService(
                self.repo,
                self.storage,
                self.cipher,
                self.settings,
                self.client_factory,
            )
            service.sync_account(account_id, job_id)
        except Exception as exc:
            self.repo.append_job_log(job_id, traceback.format_exc())
            self.repo.finish_job(
                job_id, "error", "Непередбачена помилка синхронізації", error=str(exc)
            )
            self.repo.set_account_status(account_id, "error", str(exc), touch_sync=True)
        finally:
            with self._lock:
                self._running_sync.discard(account_id)

    def _run_export(
        self,
        job_id: str,
        source_account_id: int,
        target_account_id: int,
        folder_ids: list[int],
        message_ids: list[int],
        target_prefix: str,
        include_deleted: bool,
        force: bool,
    ) -> None:
        try:
            job = self.repo.get_job(job_id)
            if not job or job["status"] not in {"queued", "running"}:
                return
            service = ExportService(
                self.repo,
                self.storage,
                self.cipher,
                self.settings,
                self.client_factory,
            )
            service.export_messages(
                source_account_id,
                target_account_id,
                job_id,
                folder_ids=folder_ids or None,
                message_ids=message_ids or None,
                target_prefix=target_prefix,
                include_deleted=include_deleted,
                force=force,
            )
        except Exception as exc:
            self.repo.append_job_log(job_id, traceback.format_exc())
            self.repo.finish_job(
                job_id, "error", "Непередбачена помилка експорту", error=str(exc)
            )
        finally:
            with self._lock:
                self._running_exports.discard(
                    (int(source_account_id), int(target_account_id))
                )

    def _scheduler_loop(self) -> None:
        if self._stop.wait(5):
            return
        while not self._stop.is_set():
            try:
                for account in self.repo.accounts_due_for_sync():
                    if self._stop.is_set():
                        break
                    self.start_sync(int(account["id"]), trigger="schedule")
            except Exception:
                print("[mailmover] Scheduler error:\n" + traceback.format_exc())
            if self._stop.wait(60):
                break
