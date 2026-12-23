from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from .config import BASE_DIR, Settings
from .export_service import ExportService
from .imap_conn import imap_session, test_connection
from .maintenance import auto_purge_expired, auto_purge_jobs
from .repository import Repository
from .security import CredentialCipher
from .storage import Storage
from .sync_service import SyncService
from .utils import iso_now, parse_int, parse_iso, utcnow


@dataclass
class _ManagedProcess:
    job_id: str
    kind: str
    proc: subprocess.Popen[Any]
    account_id: int | None
    target_account_id: int | None
    started_at: datetime
    deadline: datetime
    cancel_at: datetime | None = None
    terminate_at: datetime | None = None
    kill_at: datetime | None = None
    stop_reason: str | None = None
    finalized: bool = False


class JobManager:
    """Small scheduler/manager for a single Uvicorn instance.

    Production IMAP jobs run in isolated worker processes.  The web process
    keeps only status/control in SQLite and supervises worker lifetimes.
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
        # Tests inject a fake IMAP session; keep those calls in-process so the
        # existing service-level tests remain deterministic.
        self._subprocess_jobs = (
            bool(settings.jobs_subprocess) and client_factory is imap_session
        )
        self._lock = threading.Lock()
        self._inflight_cond = threading.Condition(self._lock)
        self._running_sync: set[int] = set()
        self._running_exports: set[tuple[int, int]] = set()
        self._running_checks: set[int] = set()
        self._processes: dict[str, _ManagedProcess] = {}
        self._inflight_requests = 0
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._watch_wake = threading.Event()
        self._scheduler_thread: threading.Thread | None = None
        self._watchdog_thread: threading.Thread | None = None
        self._started = False
        self._last_purge: datetime | None = None
        self._maintenance_mode = False
        self._last_vacuum: datetime | None = None

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        orphans = self.repo.get_active_jobs() if self._subprocess_jobs else []
        interrupted = self.repo.mark_interrupted_jobs()
        if interrupted:
            print(f"[mailmover] Позначено перервані фонові завдання: {interrupted}")
        if orphans:
            self._stop_orphan_workers(orphans)
        if self.settings.scheduler_enabled:
            self._scheduler_thread = threading.Thread(
                target=self._scheduler_loop,
                name="mailmover-scheduler",
                daemon=True,
            )
            self._scheduler_thread.start()
        if self._subprocess_jobs:
            self._watchdog_thread = threading.Thread(
                target=self._watchdog_loop,
                name="mailmover-watchdog",
                daemon=True,
            )
            self._watchdog_thread.start()

    def shutdown(self) -> None:
        self._stop.set()
        self._wake.set()
        self._watch_wake.set()
        self.executor.shutdown(wait=False, cancel_futures=True)

        with self._lock:
            managed = list(self._processes.values())
        for item in managed:
            self._safe_merge_details(
                item.job_id,
                {
                    "stop_reason": "web_shutdown",
                    "worker_stopped_at": iso_now(),
                },
            )
            self._terminate_process(item, "web_shutdown")
        for item in managed:
            try:
                item.proc.wait(timeout=2)
            except Exception:
                self._kill_process(item, "web_shutdown")

        for thread in (self._scheduler_thread, self._watchdog_thread):
            if thread and thread.is_alive():
                thread.join(timeout=2)

    def wake_scheduler(self) -> None:
        self._wake.set()

    def request_purge(self) -> None:
        self._last_purge = None
        self._wake.set()

    @property
    def maintenance_mode(self) -> bool:
        with self._inflight_cond:
            return self._maintenance_mode

    def begin_user_request(self) -> bool:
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

    # ------------------------------------------------------------------
    # Job launch
    # ------------------------------------------------------------------
    def start_test(self, account_id: int) -> str | None:
        account = self.repo.get_account(account_id)
        if not account:
            return None
        if self._subprocess_jobs and self.repo.has_active_test(account_id):
            return None
        with self._lock:
            if self._maintenance_mode:
                return None
            if account_id in self._running_sync or account_id in self._running_checks:
                return None
            self._running_checks.add(account_id)

        try:
            job = self.repo.create_job(
                "test",
                account_id=account_id,
                details={
                    "trigger": "manual",
                    "started_by": "manual",
                    "account_name": account["name"],
                    "mode": "subprocess" if self._subprocess_jobs else "inprocess-test",
                },
            )
        except Exception:
            with self._inflight_cond:
                self._running_checks.discard(int(account_id))
                self._inflight_cond.notify_all()
            raise

        try:
            self.repo.set_account_status(account_id, "checking", None)
            if self._subprocess_jobs:
                self._start_process(job, int(account_id), None)
            else:
                self.executor.submit(self._run_test_inprocess, str(job["id"]), int(account_id))
            return str(job["id"])
        except Exception as exc:
            self.repo.finish_job(
                str(job["id"]),
                "error",
                "Не вдалося запустити перевірку з'єднання",
                error=str(exc),
            )
            with self._inflight_cond:
                self._running_checks.discard(int(account_id))
                self._inflight_cond.notify_all()
            self.repo.set_account_status(account_id, "error", str(exc))
            return None

    def start_sync(self, account_id: int, trigger: str = "manual") -> str | None:
        account = self.repo.get_account(account_id)
        if not account:
            return None
        if self._subprocess_jobs and self.repo.has_active_sync(account_id):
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
                details={
                    "trigger": trigger,
                    "started_by": trigger,
                    "account_name": account["name"],
                    "mode": "subprocess" if self._subprocess_jobs else "inprocess-legacy",
                },
            )
        except Exception:
            with self._lock:
                self._running_sync.discard(int(account_id))
            raise

        try:
            if self._subprocess_jobs:
                self._start_process(job, int(account_id), None)
            else:
                self.executor.submit(self._run_sync, str(job["id"]), int(account_id))
            return str(job["id"])
        except Exception as exc:
            with self._lock:
                self._running_sync.discard(int(account_id))
            self.repo.finish_job(
                str(job["id"]),
                "error",
                "Не вдалося запустити фонове завдання",
                error=str(exc),
            )
            return None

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
        only_missing: bool = False,
    ) -> str | None:
        source = self.repo.get_account(source_account_id)
        target = self.repo.get_account(target_account_id)
        if not source or not target:
            return None
        key = (int(source_account_id), int(target_account_id))
        if self._subprocess_jobs and self.repo.has_active_export(*key):
            return None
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
            "message_ids": message_list,
            "message_count": len(message_list),
            "include_deleted": bool(include_deleted),
            "force": bool(force),
            "only_missing": bool(only_missing),
            "restore": int(source_account_id) == int(target_account_id),
            "trigger": "manual",
            "started_by": "manual",
            "mode": "subprocess" if self._subprocess_jobs else "inprocess-legacy",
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
            if self._subprocess_jobs:
                self._start_process(job, int(source_account_id), int(target_account_id))
            else:
                self.executor.submit(
                    self._run_export,
                    str(job["id"]),
                    int(source_account_id),
                    int(target_account_id),
                    folder_list,
                    message_list,
                    target_prefix,
                    include_deleted,
                    force,
                    only_missing,
                )
            return str(job["id"])
        except Exception as exc:
            with self._lock:
                self._running_exports.discard(key)
            self.repo.finish_job(
                str(job["id"]),
                "error",
                "Не вдалося запустити фонове завдання",
                error=str(exc),
            )
            return None

    def _start_process(
        self,
        job: dict[str, Any],
        account_id: int,
        target_account_id: int | None,
    ) -> _ManagedProcess:
        job_id = str(job["id"])
        kind = str(job["kind"])
        now = utcnow()
        deadline = now + timedelta(seconds=self.settings.job_timeout_seconds(kind))
        proc = self._spawn_worker(job_id)
        self.repo.merge_job_details(
            job_id,
            {
                "pid": proc.pid,
                "worker_started_at": now.isoformat(),
                "deadline_at": deadline.isoformat(),
                "last_heartbeat_at": now.isoformat(),
                "stderr_log": str(self._worker_stderr_path(job_id)),
            },
        )
        self.repo.append_job_log(
            job_id,
            f"Запущено worker-процес (PID {proc.pid}), таймаут: {int((deadline - now).total_seconds())}с",
        )
        managed = _ManagedProcess(
            job_id=job_id,
            kind=kind,
            proc=proc,
            account_id=account_id,
            target_account_id=target_account_id,
            started_at=now,
            deadline=deadline,
        )
        with self._lock:
            self._processes[job_id] = managed
        self._watch_wake.set()
        return managed

    def _worker_stderr_path(self, job_id: str) -> Path:
        directory = self.settings.data_dir / "workers"
        directory.mkdir(parents=True, exist_ok=True)
        return directory / f"{job_id}.stderr.log"

    def _spawn_worker(self, job_id: str) -> subprocess.Popen[Any]:
        cmd = [sys.executable, "-m", "app.worker", "--job-id", str(job_id)]
        stderr_path = self._worker_stderr_path(job_id)
        kwargs: dict[str, Any] = {
            "cwd": str(BASE_DIR),
            "env": os.environ.copy(),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "posix":
            kwargs["start_new_session"] = True
        with open(stderr_path, "ab") as stderr_file:
            kwargs["stderr"] = stderr_file
            return subprocess.Popen(cmd, **kwargs)

    @staticmethod
    def _worker_process_matches(pid: int, job_id: str) -> bool:
        """Verify that a stale PID really belongs to this app's worker."""
        if os.name != "posix" or pid <= 0:
            return False
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as handle:
                parts = handle.read().decode("utf-8", errors="replace").split("\0")
        except OSError:
            return False
        return "app.worker" in parts and str(job_id) in parts

    def _stop_orphan_workers(self, jobs: list[dict[str, Any]]) -> None:
        """Kill workers left behind by an unclean web-process restart."""
        for job in jobs:
            details = job.get("details") or {}
            try:
                pid = int(details.get("pid") or 0)
            except (TypeError, ValueError):
                pid = 0
            job_id = str(job["id"])
            if not self._worker_process_matches(pid, job_id):
                continue
            try:
                os.killpg(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    os.kill(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    continue
            self._safe_merge_details(
                job_id,
                {"stop_reason": "interrupted_by_restart", "worker_killed_at": iso_now()},
            )
            print(f"[mailmover] Завершено осиротений worker завдання {job_id} (PID {pid})")

    def cancel(self, job_id: str) -> None:
        job = self.repo.get_job(job_id)
        if not job:
            return
        self.repo.request_cancel(job_id)

        with self._lock:
            managed = self._processes.get(str(job_id))
        if managed is not None:
            self.repo.merge_job_details(
                job_id,
                {
                    "cancel_requested_at": iso_now(),
                    "stop_reason": "cancelled_by_user",
                },
            )
            if managed.cancel_at is None:
                managed.cancel_at = utcnow()
                managed.kill_at = utcnow() + timedelta(
                    seconds=self.settings.job_cancel_grace_seconds
                )
            self._watch_wake.set()
            return

        if job["status"] == "queued":
            self.repo.finish_job(job_id, "cancelled", "Скасовано до запуску")
            if job.get("account_id"):
                with self._inflight_cond:
                    self._running_sync.discard(int(job["account_id"]))
                    self._running_checks.discard(int(job["account_id"]))
                    self._inflight_cond.notify_all()
            if job.get("kind") == "export" and job.get("target_account_id"):
                with self._inflight_cond:
                    self._running_exports.discard(
                        (int(job["account_id"]), int(job["target_account_id"]))
                    )
                    self._inflight_cond.notify_all()

    # ------------------------------------------------------------------
    # In-process fallback (used only with injected fake IMAP clients)
    # ------------------------------------------------------------------
    def _run_test_inprocess(self, job_id: str, account_id: int) -> None:
        try:
            job = self.repo.get_job(job_id)
            if not job or job["status"] not in {"queued", "running"}:
                return
            self.repo.start_job(job_id)
            self.repo.set_account_status(account_id, "checking", None)
            account = self.repo.get_account(account_id)
            if not account:
                return
            password = self.cipher.decrypt(account["password_enc"])
            info = test_connection(account, password, self.settings)
            folder_count = info.get("folder_count")
            message = (
                f"З'єднання OK. Папок: {folder_count}"
                if folder_count is not None
                else "З'єднання OK"
            )
            self.repo.merge_job_details(job_id, {"result": info})
            self.repo.finish_job(job_id, "success", message)
            self.repo.set_account_status(account_id, "ok", None)
        except Exception as exc:
            message = str(exc) or exc.__class__.__name__
            self.repo.finish_job(job_id, "error", message, error=message)
            self.repo.set_account_status(account_id, "error", message)
        finally:
            with self._inflight_cond:
                self._running_checks.discard(int(account_id))
                self._inflight_cond.notify_all()

    def _run_sync(self, job_id: str, account_id: int) -> None:
        try:
            job = self.repo.get_job(job_id)
            if not job or job["status"] not in {"queued", "running"}:
                return
            service = SyncService(
                self.repo, self.storage, self.cipher, self.settings, self.client_factory
            )
            service.sync_account(account_id, job_id)
        except Exception as exc:
            self.repo.append_job_log(job_id, traceback.format_exc())
            self.repo.finish_job(
                job_id, "error", "Несподівана помилка синхронізації", error=str(exc)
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
        only_missing: bool = False,
    ) -> None:
        try:
            job = self.repo.get_job(job_id)
            if not job or job["status"] not in {"queued", "running"}:
                return
            service = ExportService(
                self.repo, self.storage, self.cipher, self.settings, self.client_factory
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
                only_missing=only_missing,
            )
        except Exception as exc:
            self.repo.append_job_log(job_id, traceback.format_exc())
            self.repo.finish_job(
                job_id, "error", "Несподівана помилка експорту", error=str(exc)
            )
        finally:
            with self._inflight_cond:
                self._running_exports.discard(
                    (int(source_account_id), int(target_account_id))
                )
                self._inflight_cond.notify_all()
            self._wake.set()

    # ------------------------------------------------------------------
    # Watchdog
    # ------------------------------------------------------------------
    def _watchdog_loop(self) -> None:
        poll = self.settings.watchdog_poll_seconds
        if self._stop.wait(poll):
            return
        while not self._stop.is_set():
            try:
                self._watchdog_pass()
            except Exception:
                print("[mailmover] Watchdog error:\n" + traceback.format_exc())
            self._watch_wake.wait(poll)
            self._watch_wake.clear()

    def _watchdog_pass(self) -> None:
        with self._lock:
            managed_list = list(self._processes.values())
        if not managed_list:
            return

        now = utcnow()
        grace = timedelta(seconds=self.settings.job_cancel_grace_seconds)
        stale_after = timedelta(seconds=self.settings.heartbeat_stale_seconds)

        for managed in managed_list:
            if managed.finalized:
                continue
            try:
                job = self.repo.get_job(managed.job_id)
                if job is None:
                    self._cleanup_process(managed)
                    continue

                if job["cancel_requested"] and managed.cancel_at is None:
                    managed.cancel_at = now
                    managed.kill_at = now + grace
                    self._safe_merge_details(
                        managed.job_id,
                        {
                            "cancel_requested_at": now.isoformat(),
                            "stop_reason": "cancelled_by_user",
                            "termination_deadline_at": managed.kill_at.isoformat(),
                        },
                    )

                details = job.get("details") or {}
                heartbeat = parse_iso(details.get("last_heartbeat_at"))
                heartbeat_base = heartbeat or managed.started_at
                if (
                    job["status"] == "running"
                    and heartbeat_base is not None
                    and now - heartbeat_base > stale_after
                    and managed.terminate_at is None
                ):
                    self._terminate_process(managed, "heartbeat_timeout")
                    managed.kill_at = now + grace

                if (
                    managed.cancel_at is None
                    and managed.terminate_at is None
                    and now >= managed.deadline
                ):
                    self._terminate_process(managed, "terminated_timeout")
                    managed.kill_at = now + grace

                if (
                    managed.kill_at is not None
                    and now >= managed.kill_at
                    and managed.proc.poll() is None
                ):
                    self._kill_process(managed, managed.stop_reason or "killed_timeout")

                exit_code = managed.proc.poll()
                if exit_code is not None:
                    self._finalize_process(managed, int(exit_code))
                elif job["status"] not in {"queued", "running"}:
                    # Worker persisted a final status but has not exited yet.
                    # Give it one poll cycle; details are merged on exit.
                    managed.deadline = min(
                        managed.deadline, now + timedelta(seconds=10)
                    )
            except Exception:
                print(
                    f"[mailmover] Watchdog job {managed.job_id} error:\n"
                    + traceback.format_exc()
                )

    def _terminate_process(self, managed: _ManagedProcess, reason: str) -> None:
        if managed.terminate_at is not None:
            return
        managed.terminate_at = utcnow()
        managed.stop_reason = reason
        self._safe_merge_details(
            managed.job_id,
            {
                "stop_reason": reason,
                "terminated_at": managed.terminate_at.isoformat(),
            },
        )
        self._signal_worker(managed, signal.SIGTERM)

    @staticmethod
    def _signal_worker(managed: _ManagedProcess, sig: int) -> None:
        """Signal the whole worker session where possible."""
        if os.name == "posix":
            try:
                os.killpg(managed.proc.pid, sig)
                return
            except (ProcessLookupError, PermissionError, OSError):
                pass
        try:
            managed.proc.send_signal(sig)
        except Exception:
            pass

    def _kill_process(self, managed: _ManagedProcess, reason: str) -> None:
        if managed.kill_at is None:
            managed.kill_at = utcnow()
        if reason.startswith("killed") or managed.stop_reason != reason:
            managed.stop_reason = reason
        self._signal_worker(managed, getattr(signal, "SIGKILL", signal.SIGTERM))
        self._safe_merge_details(
            managed.job_id,
            {
                "stop_reason": managed.stop_reason,
                "killed_at": utcnow().isoformat(),
            },
        )

    @staticmethod
    def _read_stderr_tail(job: dict[str, Any], limit: int = 4000) -> str:
        details = job.get("details") or {}
        raw_path = details.get("stderr_log")
        if not raw_path:
            return ""
        path = Path(str(raw_path))
        try:
            data = path.read_bytes()[-limit:]
        except OSError:
            return ""
        try:
            path.unlink()
        except OSError:
            pass
        return data.decode("utf-8", errors="replace").strip()

    def _finalize_process(self, managed: _ManagedProcess, exit_code: int) -> None:
        if managed.finalized:
            return
        managed.finalized = True
        try:
            job = self.repo.get_job(managed.job_id)
            if job and job["status"] in {"queued", "running"}:
                reason = managed.stop_reason
                cancelled = (
                    reason == "cancelled_by_user"
                    or bool(job.get("cancel_requested"))
                )
                if cancelled:
                    status = "cancelled"
                    message = "Скасовано користувачем"
                    if reason in {"terminated_timeout", "killed_timeout"}:
                        message += " (процес завершено примусово)"
                elif reason in {"terminated_timeout", "killed_timeout"}:
                    status = "error"
                    message = "Завершено за таймаутом"
                elif reason == "heartbeat_timeout":
                    status = "error"
                    message = "Worker перестав надсилати heartbeat і був зупинений"
                elif reason == "web_shutdown":
                    status = "error"
                    message = "Перервано під час зупинки сервера"
                elif exit_code == 0:
                    status = "error"
                    message = "Worker завершився без фінального статусу"
                else:
                    status = "error"
                    message = f"Worker завершився з кодом {exit_code}"

                self.repo.finish_job_if_active(
                    managed.job_id, status, message, error=message
                )
                self.repo.append_job_log(managed.job_id, message)
                if managed.kind in {"test", "sync"} and managed.account_id:
                    account_status = "partial" if cancelled and managed.kind == "sync" else "error"
                    self.repo.set_account_status(managed.account_id, account_status, message)

            stderr_tail = self._read_stderr_tail(job or {})
            if stderr_tail:
                self.repo.append_job_log(
                    managed.job_id, f"Worker stderr (tail):\n{stderr_tail}"
                )

            self._safe_merge_details(
                managed.job_id,
                {
                    "pid": None,
                    "exit_code": exit_code,
                    "worker_finished_at": utcnow().isoformat(),
                    "stop_reason": managed.stop_reason,
                },
            )
        except Exception:
            print(
                f"[mailmover] Watchdog finalize {managed.job_id} error:\n"
                + traceback.format_exc()
            )
        finally:
            self._cleanup_process(managed)
            self._wake.set()

    def _cleanup_process(self, managed: _ManagedProcess) -> None:
        managed.finalized = True
        with self._inflight_cond:
            self._processes.pop(managed.job_id, None)
            if managed.kind == "test" and managed.account_id is not None:
                self._running_checks.discard(int(managed.account_id))
            elif managed.kind == "sync" and managed.account_id is not None:
                self._running_sync.discard(int(managed.account_id))
            elif (
                managed.kind == "export"
                and managed.account_id is not None
                and managed.target_account_id is not None
            ):
                self._running_exports.discard(
                    (int(managed.account_id), int(managed.target_account_id))
                )
            self._inflight_cond.notify_all()
        self._watch_wake.set()

    def _safe_merge_details(self, job_id: str, values: dict[str, Any]) -> None:
        try:
            self.repo.merge_job_details(job_id, values)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Scheduler / maintenance
    # ------------------------------------------------------------------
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
        now = utcnow()
        timeouts: list[float] = []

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
                    "[mailmover] Автоочищення: видалено локальні копії "
                    f"{result.messages}, обсяг {result.size} байт"
                )

        job_days = parse_int(self.repo.get_setting("job_log_retention_days"), 0)
        if job_days > 0:
            deleted_jobs = auto_purge_jobs(self.repo, days=job_days, now=now)
            if deleted_jobs:
                print(f"[mailmover] Автоочищення: видалено журналів завдань {deleted_jobs}")

    def _run_vacuum_maintenance(self, now: datetime) -> None:
        print(
            "[mailmover] Технічне обслуговування: очікування завершення активних "
            "завдань/запитів перед VACUUM..."
        )
        self._begin_maintenance()
        try:
            if not self._wait_for_quiescence(timeout=1.0):
                return
            print(
                "[mailmover] Технічне обслуговування: виконується VACUUM SQLite "
                "(може тривати кілька хвилин)..."
            )
            self.repo.db.vacuum()
            self.repo.set_setting("last_vacuum_at", now.isoformat(timespec="seconds"))
            self._last_vacuum = now
            print("[mailmover] Технічне обслуговування: VACUUM завершено.")
        except Exception:
            print(
                "[mailmover] Технічне обслуговування: помилка VACUUM:\n"
                + traceback.format_exc()
            )
        finally:
            self._end_maintenance()
            self._wake.set()
