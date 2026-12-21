from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "y"}


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _resolve_path(value: str, base: Path | None = None) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = (base or BASE_DIR) / path
    return path.resolve()


def _load_or_create_secret(data_dir: Path) -> str:
    key_file = data_dir / "secret.key"
    if key_file.exists():
        value = key_file.read_text(encoding="utf-8").strip()
        if value:
            return value
    data_dir.mkdir(parents=True, exist_ok=True)
    value = secrets.token_urlsafe(48)
    key_file.write_text(value + "\n", encoding="utf-8")
    try:
        key_file.chmod(0o600)
    except OSError:
        pass
    return value


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    db_path: Path
    secret_key: str
    admin_password: str
    host: str = "127.0.0.1"
    port: int = 8000
    cookie_secure: bool = False
    session_max_age: int = 12 * 60 * 60
    scheduler_enabled: bool = True
    job_workers: int = 2
    jobs_subprocess: bool = True
    imap_timeout: int = 120
    connect_timeout: int = 15
    test_timeout_seconds: int = 90
    sync_timeout_minutes: int = 120
    export_timeout_minutes: int = 120
    job_cancel_grace_seconds: int = 15
    heartbeat_interval_seconds: int = 15
    heartbeat_stale_seconds: int = 120
    watchdog_poll_seconds: int = 2
    fetch_batch: int = 40
    page_size: int = 50
    log_level: str = "info"
    access_log: bool = True
    app_name: str = "MailMover"
    examples_dir: Path = field(default_factory=lambda: BASE_DIR / "examples")

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv(BASE_DIR / ".env")
        data_dir = _resolve_path(os.getenv("MAILMOVER_DATA_DIR", "./data"))
        data_dir.mkdir(parents=True, exist_ok=True)
        db_path = _resolve_path(
            os.getenv("MAILMOVER_DB_PATH", str(data_dir / "mailmover.sqlite3"))
        )
        secret_key = os.getenv("MAILMOVER_SECRET_KEY", "").strip()
        if not secret_key:
            secret_key = _load_or_create_secret(data_dir)
        return cls(
            data_dir=data_dir,
            db_path=db_path,
            secret_key=secret_key,
            admin_password=os.getenv("MAILMOVER_ADMIN_PASSWORD", ""),
            host=os.getenv("MAILMOVER_HOST", "127.0.0.1"),
            port=_env_int("MAILMOVER_PORT", 8000),
            cookie_secure=_env_bool("MAILMOVER_COOKIE_SECURE", False),
            session_max_age=_env_int("MAILMOVER_SESSION_MAX_AGE", 12 * 60 * 60),
            scheduler_enabled=_env_bool("MAILMOVER_SCHEDULER", True),
            job_workers=max(1, _env_int("MAILMOVER_JOB_WORKERS", 2)),
            jobs_subprocess=_env_bool("MAILMOVER_JOB_SUBPROCESS", True),
            imap_timeout=max(10, _env_int("MAILMOVER_IMAP_TIMEOUT", 120)),
            connect_timeout=max(3, _env_int("MAILMOVER_CONNECT_TIMEOUT", 15)),
            test_timeout_seconds=max(15, _env_int("MAILMOVER_TEST_TIMEOUT_SECONDS", 90)),
            sync_timeout_minutes=max(1, _env_int("MAILMOVER_SYNC_TIMEOUT_MINUTES", 120)),
            export_timeout_minutes=max(1, _env_int("MAILMOVER_EXPORT_TIMEOUT_MINUTES", 120)),
            job_cancel_grace_seconds=max(5, _env_int("MAILMOVER_JOB_CANCEL_GRACE_SECONDS", 15)),
            heartbeat_interval_seconds=max(
                5, _env_int("MAILMOVER_HEARTBEAT_INTERVAL_SECONDS", 15)
            ),
            heartbeat_stale_seconds=max(
                30, _env_int("MAILMOVER_HEARTBEAT_STALE_SECONDS", 120)
            ),
            watchdog_poll_seconds=max(1, _env_int("MAILMOVER_WATCHDOG_POLL_SECONDS", 2)),
            fetch_batch=max(1, _env_int("MAILMOVER_FETCH_BATCH", 40)),
            page_size=max(10, _env_int("MAILMOVER_PAGE_SIZE", 50)),
            log_level=os.getenv("MAILMOVER_LOG_LEVEL", "info").strip().lower() or "info",
            access_log=_env_bool("MAILMOVER_ACCESS_LOG", True),
        )

    def job_timeout_seconds(self, kind: str) -> int:
        """Hard wall-clock limit for one IMAP job."""
        if kind == "test":
            return self.test_timeout_seconds
        if kind == "sync":
            return self.sync_timeout_minutes * 60
        if kind == "export":
            return self.export_timeout_minutes * 60
        return max(self.test_timeout_seconds, self.sync_timeout_minutes * 60)

    @property
    def templates_dir(self) -> Path:
        return BASE_DIR / "app" / "templates"

    @property
    def static_dir(self) -> Path:
        return BASE_DIR / "app" / "static"
