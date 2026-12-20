from __future__ import annotations

import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Iterable

from .config import Settings
from .export_service import ExportService
from .imap_conn import imap_session, test_connection
from .maintenance import auto_purge_expired, auto_purge_jobs
from .repository import Repository
from .security import CredentialCipher
from .storage import Storage
from .sync_service import SyncService
from .sync_utils import friendly_imap_error
from .utils import parse_int, parse_iso, utcnow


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
        self._inflight_cond = threading.Condition(self._lock)
        self._running_sync: set[int] = set()
        self._running_exports: set[tuple[int, int]] = set()
        self._running_checks: set[int] = set()
        self._inflight_requests = 0
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._scheduler_thread: threading.Thread | None = None
        self._started = False
        self._last_purge: datetime | None = None
        self._maintenance_mode = False
        self._last_vacuum: datetime | None = None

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
        self._wake.set()
        self.executor.shutdown(wait=False, cancel_futures=True)
        if self._scheduler_thread and self._scheduler_thread.is_alive():
            self._scheduler_thread.join(timeout=2)

    def wake_scheduler(self) -> None:
        """Ask the scheduler to recompute its next deadline.

        Called after account/settings changes and when a job finishes, so the
        scheduler can sleep without periodically polling SQLite.
        """
        self._wake.set()

    def request_purge(self) -> None:
        self._last_purge = None
        self._wake.set()

    @property
    def maintenance_mode(self) -> bool:
        with self._inflight_cond:
            return self._maintenance_mode

    def begin_user_request(self) -> bool:
        """Register a web request; returns False when maintenance blocks it."""
        with self._inflight_cond:
            if self._maintenance_mode:
                return False
            self._inflight_requests += 1
            return True

    def end_user_request(self) -> None:
        with self._inflight_cond:
            self._inflight_requests = max(0, self._inflight_requests - 1)
            if self._inflight_requests == 0:
                self._inflight_cond.notify_all()

    def _begin_maintenance(self) -> None:
        with self._inflight_cond:
            self._maintenance_mode = True
            self._inflight_cond.notify_all()

    def _end_maintenance(self) -> None:
        with self._inflight_cond:
            self._maintenance_mode = False
            self._inflight_cond.notify_all()

    def _wait_for_quiescence(self, timeout: float = 1.0) -> bool:
        with self._inflight_cond:
            while not self._stop.is_set():
                if (
                    not self._running_sync
                    and not self._running_exports
                    and not self._running_checks
                    and self._inflight_requests == 0
                ):
                    return True
                self._inflight_cond.wait(timeout=timeout)
            return (
                not self._running_sync
                and not self._running_exports
                and not self._running_checks
                and self._inflight_requests == 0
            )

    def has_running_jobs(self) -> bool:
        with self._inflight_cond:
            return bool(self._running_sync or self._running_exports or self._running_checks)

    def is_sync_running(self, account_id: int) -> bool:
        with self._lock:
            return int(account_id) in self._running_sync

    def is_check_running(self, account_id: int) -> bool:
        with self._lock:
            return int(account_id) in self._running_checks

    def is_export_running(self, account_id: int) -> bool:
        account_id = int(account_id)
        with self._lock:
            return any(account_id in pair for pair in self._running_exports)

    def start_test(self, account_id: int) -> bool:
        account = self.repo.get_account(account_id)
        if not account:
            return False
        with self._lock:
            if self._maintenance_mode:
                return False
            if account_id in self._running_sync or account_id in self._running_checks:
                return False
            self._running_checks.add(account_id)
        try:
            self.repo.set_account_status(account_id, "checking", None)
        except Exception:
            with self._inflight_cond:
                self._running_checks.discard(account_id)
                self._inflight_cond.notify_all()
            raise
        try:
            self.executor.submit(self._run_test, account_id)
        except Exception as exc:
            with self._inflight_cond:
                self._running_checks.discard(account_id)
                self._inflight_cond.notify_all()
            self.repo.set_account_status(account_id, "error", str(exc))
            return False
        return True

    def _run_test(self, account_id: int) -> None:
        try:
            account = self.repo.get_account(account_id)
            if not account:
                return
            password = self.cipher.decrypt(account["password_enc"])
            info = test_connection(account, password, self.settings)
            folder_count = info.get("folder_count")
            self.repo.set_account_status(account_id, "ok", None)
            print(
                f"[mailmover] Перевірка з'єднання OK: {account['name']} (папок: {folder_count})"
            )
        except Exception as exc:
            message = friendly_imap_error(exc)
            try:
                self.repo.set_account_status(account_id, "error", message)
            except Exception:
                pass
            print(f"[mailmover] Перевірка з'єднання: помилка: {message}")
        finally:
            with self._inflight_cond:
                self._running_checks.discard(int(account_id))
                self._inflight_cond.notify_all()


    def start_sync(self, account_id: int, trigger: str = "manual") -> str | None:
        account = self.repo.get_account(account_id)
        if not account:
            return None
        with self._lock:
            if self._maintenance_mode:
                return None
            if account_id in self._running_sync or account_id in self._running_checks:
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
            if self._maintenance_mode:
                return None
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
            with self._inflight_cond:
                self._running_sync.discard(account_id)
                self._inflight_cond.notify_all()
            self._wake.set()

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
            with self._inflight_cond:
                self._running_exports.discard(
                    (int(source_account_id), int(target_account_id))
                )
                self._inflight_cond.notify_all()
            self._wake.set()

    def _scheduler_loop(self) -> None:
        if self._stop.wait(5):
            return
        while not self._stop.is_set():
            try:
                timeout = self._scheduler_pass()
            except Exception:
                print("[mailmover] Scheduler error:\n" + traceback.format_exc())
                timeout = 60.0
            if self._stop.is_set():
                break
            self._wake.wait(timeout)
            self._wake.clear()

    def _scheduler_pass(self) -> float | None:
        """Run due maintenance/syncs and return seconds until the next wake.

        ``None`` means "sleep until an external event calls wake_scheduler".
        """
        now = utcnow()
        timeouts: list[float] = []

        # Monthly VACUUM: full maintenance window (blocks UI/jobs).
        # Run at most once per 30 days. If never run before, schedule first run
        # 30 days from now (do not block a fresh/existing install on startup).
        vacuum_interval = timedelta(days=30)
        last_vacuum = parse_iso(self.repo.get_setting("last_vacuum_at"))
        self._last_vacuum = last_vacuum
        if last_vacuum is None:
            self.repo.set_setting("last_vacuum_at", now.isoformat(timespec="seconds"))
            last_vacuum = now
            self._last_vacuum = last_vacuum
        if now - last_vacuum >= vacuum_interval:
            self._run_vacuum_maintenance(now)
            now = utcnow()
            last_vacuum = parse_iso(self.repo.get_setting("last_vacuum_at")) or self._last_vacuum
            self._last_vacuum = last_vacuum
        if last_vacuum is not None:
            next_vacuum = last_vacuum + vacuum_interval
            timeouts.append(max(0.0, (next_vacuum - now).total_seconds()))

        # Auto-purge is a daily maintenance task, not a polling loop.
        purge_interval = timedelta(hours=24)
        if self._last_purge is None or now - self._last_purge >= purge_interval:
            self._run_auto_purge(now)
            self._last_purge = now
        if self._last_purge is not None:
            next_purge = self._last_purge + purge_interval
            timeouts.append(max(0.0, (next_purge - now).total_seconds()))

        due_ids: list[int] = []
        next_due: datetime | None = None
        for account in self.repo.list_scheduled_accounts():
            account_id = int(account["id"])
            if self.is_sync_running(account_id):
                continue
            interval = int(account.get("sync_interval_minutes") or 0)
            if interval <= 0:
                continue
            last_sync = parse_iso(account.get("last_sync_at"))
            if last_sync is None:
                due_ids.append(account_id)
                continue
            due_at = last_sync + timedelta(minutes=interval)
            if due_at <= now:
                due_ids.append(account_id)
            elif next_due is None or due_at < next_due:
                next_due = due_at

        started = 0
        for account_id in due_ids:
            if self._stop.is_set():
                break
            if self.start_sync(account_id, trigger="schedule"):
                started += 1

        if started:
            # Sync completion calls wake_scheduler(); this is only a safety net.
            timeouts.append(300.0)
        elif due_ids:
            timeouts.append(60.0)
        elif next_due is not None:
            timeouts.append(max(0.0, (next_due - now).total_seconds()))

        return min(timeouts) if timeouts else None

    def _run_auto_purge(self, now: datetime) -> None:
        days = parse_int(self.repo.get_setting("auto_purge_days"), 0)
        if days > 0:
            with self._lock:
                running = set(self._running_sync)
                for source_id, target_id in self._running_exports:
                    running.add(source_id)
                    running.add(target_id)
            result = auto_purge_expired(
                self.repo,
                self.storage,
                days=days,
                now=now,
                skip_account_ids=running,
            )
            if result.messages:
                print(
                    "[mailmover] Автоочищення: видалено локальних копій "
                    f"{result.messages}, обсяг {result.size} байт"
                )

        job_days = parse_int(self.repo.get_setting("job_log_retention_days"), 0)
        if job_days > 0:
            deleted_jobs = auto_purge_jobs(self.repo, days=job_days, now=now)
            if deleted_jobs:
                print(f"[mailmover] Автоочищення: видалено записів журналу завдань {deleted_jobs}")

    def _run_vacuum_maintenance(self, now: datetime) -> None:
        """Run SQLite VACUUM in an exclusive maintenance window.

        Blocks new jobs/UI (maintenance mode) and waits for running jobs
        and in-flight web requests before touching the DB.
        """
        print("[mailmover] Технічне обслуговування: очікування завершення активних завдань/запитів перед VACUUM...")
        self._begin_maintenance()
        try:
            if not self._wait_for_quiescence(timeout=1.0):
                return

            print("[mailmover] Технічне обслуговування: виконується VACUUM SQLite (вебінтерфейс тимчасово заблоковано)...")
            self.repo.db.vacuum()
            self.repo.set_setting("last_vacuum_at", now.isoformat(timespec="seconds"))
            self._last_vacuum = now
            print("[mailmover] Технічне обслуговування: VACUUM завершено.")
        except Exception:
            print("[mailmover] Технічне обслуговування: помилка VACUUM:\n" + traceback.format_exc())
        finally:
            self._end_maintenance()
            self._wake.set()
