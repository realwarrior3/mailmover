from __future__ import annotations

import contextlib
from datetime import datetime, timezone
from typing import Any, Iterator

import pytest

from app.config import Settings
from app.db import Database
from app.repository import Repository
from app.security import CredentialCipher
from app.storage import Storage
from app.utils import set_display_timezone


@pytest.fixture(autouse=True)
def reset_display_timezone():
    set_display_timezone("system")
    yield
    set_display_timezone("system")


def make_settings(tmp_path) -> Settings:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    return Settings(
        data_dir=data_dir,
        db_path=data_dir / "test.sqlite3",
        secret_key="test-secret-key-" + "x" * 32,
        admin_password="test-password",
        scheduler_enabled=False,
        job_workers=1,
    )


@pytest.fixture()
def settings(tmp_path) -> Settings:
    return make_settings(tmp_path)


@pytest.fixture()
def db(settings: Settings) -> Database:
    database = Database(settings.db_path)
    database.initialize()
    return database


@pytest.fixture()
def repo(db: Database) -> Repository:
    return Repository(db)


@pytest.fixture()
def storage(settings: Settings) -> Storage:
    return Storage(settings.data_dir)


@pytest.fixture()
def cipher(settings: Settings) -> CredentialCipher:
    return CredentialCipher(settings.secret_key)


def create_account(
    repo: Repository,
    storage: Storage,
    cipher: CredentialCipher,
    *,
    name: str = "Test",
    email: str = "test@example.com",
) -> int:
    account_id = repo.create_account(
        {
            "name": name,
            "email": email,
            "host": "127.0.0.1",
            "port": 993,
            "username": email,
            "password_enc": cipher.encrypt("secret"),
            "ssl_mode": "ssl",
            "verify_tls": False,
            "sync_enabled": True,
            "sync_interval_minutes": 0,
        }
    )
    storage.ensure_account(account_id, name, email)
    return account_id


def add_local_message(
    repo: Repository,
    storage: Storage,
    account_id: int,
    folder_id: int,
    *,
    uid: int,
    subject: str = "Test subject",
    remote_deleted: bool = False,
    remote_deleted_at: str | None = None,
) -> int:
    from app.mime import parse_message

    raw = raw_message(subject=subject, message_id=f"<{uid}@example.com>")
    parsed = parse_message(raw, INTERNAL_DATE)
    local_id = f"local-{uid}"
    storage_path = storage.write_message(
        account_id,
        ["INBOX"],
        local_id,
        raw,
        {"flags": [], "sha256": parsed.sha256},
    )
    return repo.insert_message(
        {
            "local_id": local_id,
            "account_id": account_id,
            "folder_id": folder_id,
            "uid": uid,
            "uidvalidity": 111,
            "message_id": parsed.message_id,
            "subject": parsed.subject,
            "from_addr": parsed.from_addr,
            "to_addr": parsed.to_addr,
            "cc_addr": parsed.cc_addr,
            "date_utc": parsed.date_utc,
            "internal_date": parsed.internal_date,
            "size": parsed.size,
            "flags": [],
            "sha256": parsed.sha256,
            "storage_path": storage_path,
            "remote_deleted": remote_deleted,
            "remote_deleted_at": remote_deleted_at,
        }
    )


def raw_message(
    *,
    subject: str = "Test subject",
    sender: str = "sender@example.com",
    body: str = "Test body",
    message_id: str = "<test-1@example.com>",
) -> bytes:
    return (
        f"From: {sender}\r\n"
        f"To: test@example.com\r\n"
        f"Subject: {subject}\r\n"
        f"Date: Tue, 01 Oct 2024 10:00:00 +0000\r\n"
        f"Message-ID: {message_id}\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: text/plain; charset=\"utf-8\"\r\n"
        "\r\n"
        f"{body}\r\n"
    ).encode("utf-8")


INTERNAL_DATE = datetime(2024, 10, 1, 12, 30, tzinfo=timezone.utc)


class FakeIMAP:
    """Minimal stand-in for imapclient.IMAPClient used by the services."""

    def __init__(
        self,
        folders: list[tuple[list[bytes], bytes, bytes]],
        messages: dict[str, dict[int, dict[str, Any]]],
        *,
        uidvalidity: int = 111,
    ):
        self._folders = folders
        self._messages = messages
        self._uidvalidities = {name: uidvalidity for name in messages}
        self._uidvalidities.setdefault("INBOX", uidvalidity)
        self.selected: str | None = None
        self.fetches: list[list[int]] = []

    def list_folders(self):
        return list(self._folders)

    def select_folder(self, name: str, readonly: bool = False):
        self.selected = name
        return {b"UIDVALIDITY": self._uidvalidities.get(name, 111)}

    def search(self, criteria):
        assert criteria == "ALL"
        return sorted(self._messages.get(self.selected or "", {}))

    def fetch(self, uids, fields):
        self.fetches.append(list(uids))
        result: dict[int, dict[Any, Any]] = {}
        messages = self._messages.get(self.selected or "", {})
        for uid in uids:
            entry = messages.get(int(uid))
            if not entry:
                continue
            data: dict[Any, Any] = {}
            for field in fields:
                upper = field.upper()
                if upper == "RFC822":
                    data[b"RFC822"] = entry["raw"]
                elif upper == "FLAGS":
                    data[b"FLAGS"] = entry.get("flags", ())
                elif upper == "INTERNALDATE":
                    data[b"INTERNALDATE"] = entry.get("internal_date", INTERNAL_DATE)
                elif upper == "RFC822.SIZE":
                    data[b"RFC822.SIZE"] = len(entry["raw"])
            result[int(uid)] = data
        return result

    def logout(self):
        pass

    def shutdown(self):
        pass


class FakeTargetIMAP(FakeIMAP):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.created: list[str] = []
        self.subscribed: list[str] = []
        self.appended: list[dict[str, Any]] = []

    def create_folder(self, name: str):
        if name in self.created:
            raise RuntimeError("already exists")
        self.created.append(name)
        self._folders.append(([b"\\HasNoChildren"], b"/", name.encode("utf-8")))

    def folder_exists(self, name: str) -> bool:
        return any(raw_name.decode("utf-8") == name for _flags, _delim, raw_name in self._folders)

    def subscribe_folder(self, name: str):
        self.subscribed.append(name)

    def append(self, folder: str, msg: bytes, flags=(), msg_time=None):
        self.appended.append(
            {"folder": folder, "raw": msg, "flags": list(flags), "msg_time": msg_time}
        )
        return f"[APPENDUID 9999 {100 + len(self.appended)}]"


@contextlib.contextmanager
def _session(client: FakeIMAP) -> Iterator[FakeIMAP]:
    yield client


def factory_for(client: FakeIMAP, calls: list[tuple[dict[str, Any], str, Settings]]):
    def factory(account, password, settings):
        calls.append((account, password, settings))
        return _session(client)

    return factory
