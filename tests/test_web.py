from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


def extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, html[:500]
    return match.group(1)


@pytest.fixture()
def client(settings):
    application = create_app(settings)
    with TestClient(application) as test_client:
        yield test_client


def login(client: TestClient) -> None:
    page = client.get("/login")
    response = client.post(
        "/login",
        data={"password": settings_password(), "csrf_token": extract_csrf(page.text)},
        follow_redirects=False,
    )
    assert response.status_code == 303


def settings_password() -> str:
    return "test-password"


def test_requires_authentication(client):
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].endswith("/login")

    response = client.get("/health")
    assert response.status_code == 200


def test_login_rejects_bad_password_and_csrf(client):
    page = client.get("/login")
    token = extract_csrf(page.text)

    response = client.post(
        "/login",
        data={"password": "wrong", "csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"].endswith("/login")

    response = client.post(
        "/login",
        data={"password": settings_password(), "csrf_token": "wrong"},
        follow_redirects=False,
    )
    assert response.status_code == 400


def test_login_and_dashboard(client):
    login(client)
    response = client.get("/")
    assert response.status_code == 200
    assert "Огляд архіву" in response.text

    for path in ["/accounts", "/accounts/new", "/exports", "/jobs"]:
        response = client.get(path)
        assert response.status_code == 200, path


def test_account_create_edit_delete(client):
    login(client)
    page = client.get("/accounts/new")
    token = extract_csrf(page.text)

    response = client.post(
        "/accounts",
        data={
            "csrf_token": token,
            "name": "Робоча пошта",
            "email": "work@example.com",
            "host": "127.0.0.1",
            "port": "993",
            "username": "work@example.com",
            "password": "secret",
            "ssl_mode": "ssl",
            "allow_insecure_tls": "1",
            "sync_enabled": "1",
            "sync_interval_minutes": "60",
            "notes": "legacy",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/accounts/")

    detail = client.get(location)
    assert detail.status_code == 200
    assert "Робоча пошта" in detail.text
    assert "без перевірки TLS" in detail.text

    account_id = location.rsplit("/", 1)[-1]
    edit = client.get(f"/accounts/{account_id}/edit")
    token = extract_csrf(edit.text)
    response = client.post(
        f"/accounts/{account_id}",
        data={
            "csrf_token": token,
            "name": "Оновлена",
            "email": "work@example.com",
            "host": "127.0.0.1",
            "port": "993",
            "username": "work@example.com",
            "password": "",
            "ssl_mode": "ssl",
            "sync_enabled": "1",
            "sync_interval_minutes": "30",
            "notes": "",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    detail = client.get(f"/accounts/{account_id}")
    assert "Оновлена" in detail.text

    token = extract_csrf(detail.text)
    response = client.post(
        f"/accounts/{account_id}/delete",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert client.get(f"/accounts/{account_id}").status_code == 404


def test_account_validation_errors_are_rendered(client):
    login(client)
    page = client.get("/accounts/new")
    token = extract_csrf(page.text)
    response = client.post(
        "/accounts",
        data={
            "csrf_token": token,
            "name": "",
            "email": "not-an-email",
            "host": "imap://bad/path",
            "port": "0",
            "username": "",
            "password": "",
            "ssl_mode": "nope",
        },
    )
    assert response.status_code == 200
    assert "коректну поштову адресу" in response.text


def test_export_page_requires_two_accounts(client, repo, storage, cipher):
    from .conftest import create_account

    create_account(repo, storage, cipher, name="A", email="a@example.com")
    create_account(repo, storage, cipher, name="B", email="b@example.com")
    login(client)
    response = client.get("/exports?source_account_id=1&target_account_id=2")
    assert response.status_code == 200
    assert "Експорт між акаунтами" in response.text


def test_browse_message_and_download_pages(client, repo, storage, cipher):
    from app.mime import parse_message

    from .conftest import create_account, raw_message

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
    raw = raw_message(subject="Перегляд листа", body="Тіло для перегляду")
    parsed = parse_message(raw)
    storage_path = storage.write_message(
        account_id,
        ["INBOX"],
        "local-1",
        raw,
        {"flags": ["\\Seen"], "sha256": parsed.sha256},
    )
    message_id = repo.insert_message(
        {
            "local_id": "local-1",
            "account_id": account_id,
            "folder_id": folder_id,
            "uid": 1,
            "uidvalidity": 111,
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
            "storage_path": storage_path,
        }
    )
    login(client)

    response = client.get(f"/accounts/{account_id}")
    assert response.status_code == 200
    assert "Перегляд листа" not in response.text

    response = client.get(f"/accounts/{account_id}/browse?folder_id={folder_id}")
    assert response.status_code == 200
    assert "Перегляд листа" in response.text
    assert "Тіло для перегляду" not in response.text

    response = client.get(
        f"/accounts/{account_id}/browse?folder_id={folder_id}&q=Перегляд"
    )
    assert response.status_code == 200
    assert "Перегляд листа" in response.text

    response = client.get(f"/accounts/{account_id}/messages/{message_id}")
    assert response.status_code == 200
    assert "Тіло для перегляду" in response.text

    response = client.get(f"/accounts/{account_id}/messages/{message_id}/download")
    assert response.status_code == 200
    assert response.content == raw
    assert response.headers["content-type"].startswith("message/rfc822")

    response = client.get(f"/exports?source_account_id={account_id}")
    assert response.status_code == 200
    assert "INBOX" in response.text


def test_settings_page_saves_timezone_and_purge_days(client, repo):
    login(client)
    page = client.get("/settings")
    assert page.status_code == 200
    assert "Часовий пояс" in page.text
    assert "Зберігати журнал завдань, днів" in page.text

    token = extract_csrf(page.text)
    response = client.post(
        "/settings",
        data={
            "csrf_token": token,
            "timezone": "UTC",
            "auto_purge_days": "7",
            "job_log_retention_days": "14",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert repo.get_settings() == {
        "timezone": "UTC",
        "auto_purge_days": "7",
        "job_log_retention_days": "14",
        "last_vacuum_at": "",
    }

    page = client.get("/settings")
    assert 'value="UTC"' in page.text

    token = extract_csrf(page.text)
    response = client.post(
        "/settings",
        data={
            "csrf_token": token,
            "timezone": "Nope/Nope",
            "auto_purge_days": "7",
            "job_log_retention_days": "14",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert repo.get_setting("timezone") == "UTC"

    token = extract_csrf(client.get("/settings").text)
    response = client.post(
        "/settings",
        data={
            "csrf_token": token,
            "timezone": "UTC",
            "auto_purge_days": "not-a-number",
            "job_log_retention_days": "14",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert repo.get_setting("auto_purge_days") == "7"

    token = extract_csrf(client.get("/settings").text)
    response = client.post(
        "/settings",
        data={
            "csrf_token": token,
            "timezone": "UTC",
            "auto_purge_days": "7",
            "job_log_retention_days": "not-a-number",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert repo.get_setting("job_log_retention_days") == "14"

def test_purge_routes_remove_local_messages(client, repo, storage, cipher):
    from .conftest import add_local_message, create_account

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
    remote_deleted = add_local_message(
        repo,
        storage,
        account_id,
        folder_id,
        uid=1,
        subject="Видалений на сервері",
        remote_deleted=True,
        remote_deleted_at="2024-01-01T00:00:00+00:00",
    )
    active = add_local_message(
        repo, storage, account_id, folder_id, uid=2, subject="Активний"
    )
    remote_path = storage.resolve(
        repo.get_message(account_id, remote_deleted)["storage_path"]
    )
    active_path = storage.resolve(repo.get_message(account_id, active)["storage_path"])

    login(client)
    detail = client.get(f"/accounts/{account_id}")
    token = extract_csrf(detail.text)
    response = client.post(
        f"/accounts/{account_id}/purge/remote-deleted",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert not remote_path.exists()
    assert repo.get_message(account_id, remote_deleted) is None
    assert active_path.exists()
    assert repo.get_message(account_id, active) is not None

    detail = client.get(f"/accounts/{account_id}")
    token = extract_csrf(detail.text)
    response = client.post(
        f"/accounts/{account_id}/purge/all",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert not active_path.exists()
    assert repo.total_messages()[0] == 0
