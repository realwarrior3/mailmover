from __future__ import annotations

import math
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.templating import Jinja2Templates

from .maintenance import purge_messages
from .mime import extract_text_preview
from .repository import Repository
from .security import csrf_matches, new_csrf_token, verify_admin_password
from .storage import filename_for_subject
from .utils import (
    format_dt,
    get_display_timezone,
    human_size,
    is_valid_timezone,
    parse_int,
    set_display_timezone,
    system_timezone_label,
    timezone_choices,
    truncate,
)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

ACCOUNT_STATUS = {
    "new": "Новий",
    "ok": "OK",
    "syncing": "Синхронізація",
    "checking": "Перевірка...",
    "partial": "Частково",
    "error": "Помилка",
}

JOB_STATUS = {
    "queued": "У черзі",
    "running": "Виконується",
    "success": "Успіх",
    "partial": "Частково",
    "error": "Помилка",
    "cancelled": "Скасовано",
}

FLAG_LABELS = {
    "\\seen": "Прочитано",
    "\\answered": "Відповідь",
    "\\flagged": "Позначено",
    "\\deleted": "Видалено",
    "\\draft": "Чернетка",
    "\\recent": "Нове",
}


def ensure_csrf(request: Request) -> str:
    token = request.session.get("csrf_token")
    if not token:
        token = new_csrf_token()
        request.session["csrf_token"] = token
    return token


def _template_context(request: Request) -> dict[str, Any]:
    settings = getattr(request.app.state, "settings", None)
    return {
        "app_name": getattr(settings, "app_name", "MailMover"),
        "csrf_token": ensure_csrf(request),
        "flashes": request.session.pop("_flashes", []),
        "current_path": request.url.path,
    }


templates = Jinja2Templates(
    directory=str(TEMPLATES_DIR),
    context_processors=[_template_context],
)
templates.env.filters["dt"] = format_dt
templates.env.filters["size"] = human_size
templates.env.filters["truncate_text"] = lambda value, length=120: truncate(value, length)
templates.env.filters["flag_label"] = lambda value: FLAG_LABELS.get(str(value).casefold(), value)
templates.env.filters["account_status"] = lambda value: ACCOUNT_STATUS.get(str(value), value)
templates.env.filters["job_status"] = lambda value: JOB_STATUS.get(str(value), value)


def _job_kind_label(value: Any) -> str:
    kind = str(value or "")
    if kind == "sync":
        return "Синхронізація"
    if kind == "export":
        return "Експорт"
    if kind == "test":
        return "Перевірка з'єднання"
    return kind or "Завдання"


templates.env.filters["job_kind"] = _job_kind_label


def render(request: Request, name: str, status_code: int = 200, **context: Any):
    return templates.TemplateResponse(request, name, context, status_code=status_code)


def flash(request: Request, message: str, level: str = "info") -> None:
    flashes = request.session.setdefault("_flashes", [])
    flashes.append({"message": message, "level": level})
    request.session["_flashes"] = flashes


def require_auth(request: Request) -> None:
    if not request.session.get("authenticated"):
        raise HTTPException(
            status_code=303,
            headers={"Location": str(request.url_for("login"))},
        )


def verify_csrf(request: Request, token: str) -> None:
    if not csrf_matches(request.session.get("csrf_token"), token):
        raise HTTPException(status_code=400, detail="Недійсний CSRF-токен. Оновіть сторінку.")


def get_repo(request: Request) -> Repository:
    return request.app.state.repo


def get_settings(request: Request):
    return request.app.state.settings


def get_storage(request: Request):
    return request.app.state.storage


def get_manager(request: Request):
    return request.app.state.jobs


auth_router = APIRouter()
router = APIRouter(dependencies=[Depends(require_auth)])


# ----------------------------------------------------------------------
# Authentication
# ----------------------------------------------------------------------
@auth_router.get("/login", response_class=HTMLResponse, name="login")
def login_page(request: Request):
    if request.session.get("authenticated"):
        return RedirectResponse("/", status_code=303)
    settings = get_settings(request)
    return render(
        request,
        "login.html",
        auth_configured=bool(settings.admin_password),
    )


@auth_router.post("/login", name="login_post")
def login_submit(
    request: Request,
    password: str = Form(""),
    csrf_token: str = Form(""),
):
    verify_csrf(request, csrf_token)
    settings = get_settings(request)
    ensure_csrf(request)
    if not settings.admin_password:
        flash(
            request,
            "Вхід заблоковано: задайте MAILMOVER_ADMIN_PASSWORD у .env і перезапустіть сервіс.",
            "error",
        )
        return RedirectResponse("/login", status_code=303)
    if not verify_admin_password(password, settings.admin_password):
        flash(request, "Неправильний пароль", "error")
        return RedirectResponse("/login", status_code=303)
    request.session.clear()
    request.session["authenticated"] = True
    request.session["csrf_token"] = new_csrf_token()
    return RedirectResponse("/", status_code=303)


@router.post("/logout", name="logout")
def logout(request: Request, csrf_token: str = Form("")):
    verify_csrf(request, csrf_token)
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


# ----------------------------------------------------------------------
# Dashboard
# ----------------------------------------------------------------------
@router.get("/", response_class=HTMLResponse, name="dashboard")
def dashboard(request: Request):
    repo = get_repo(request)
    settings = get_settings(request)
    accounts = repo.list_accounts()
    jobs = repo.list_jobs(8)
    stats = repo.dashboard_stats()
    return render(
        request,
        "dashboard.html",
        accounts=accounts,
        jobs=jobs,
        stats=stats,
        auth_configured=bool(settings.admin_password),
    )


# ----------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------
@router.get("/settings", response_class=HTMLResponse, name="settings")
def settings_page(request: Request):
    repo = get_repo(request)
    values = repo.get_settings()
    last_vacuum_at = repo.get_setting("last_vacuum_at", "")
    return render(
        request,
        "settings.html",
        values=values,
        timezone_options=timezone_choices(),
        system_timezone=system_timezone_label(),
        current_time=datetime.now(get_display_timezone()).strftime(
            "%d.%m.%Y %H:%M:%S %Z"
        ),
        last_vacuum_at=last_vacuum_at,
    )


@router.post("/settings", name="settings_save")
def settings_save(
    request: Request,
    timezone: str = Form("system"),
    auto_purge_days: str = Form("30"),
    job_log_retention_days: str = Form("30"),
    csrf_token: str = Form(""),
):
    verify_csrf(request, csrf_token)
    repo = get_repo(request)
    timezone = timezone.strip() or "system"
    if not is_valid_timezone(timezone):
        flash(
            request,
            f"Невірний часовий пояс «{timezone}». Використовуйте назву IANA, наприклад Europe/Kyiv.",
            "error",
        )
        return RedirectResponse("/settings", status_code=303)

    raw_days = auto_purge_days.strip()
    if not raw_days.isdigit():
        flash(request, "Кількість днів автоочищення має бути числом від 0 до 3650.", "error")
        return RedirectResponse("/settings", status_code=303)
    days = parse_int(raw_days, 0)
    if days < 0 or days > 3650:
        flash(request, "Кількість днів автоочищення має бути від 0 до 3650 днів.", "error")
        return RedirectResponse("/settings", status_code=303)

    raw_job_days = job_log_retention_days.strip()
    if not raw_job_days.isdigit():
        flash(request, "Кількість днів зберігання журналу завдань має бути числом від 0 до 3650.", "error")
        return RedirectResponse("/settings", status_code=303)
    job_days = parse_int(raw_job_days, 0)
    if job_days < 0 or job_days > 3650:
        flash(request, "Кількість днів зберігання журналу завдань має бути від 0 до 3650 днів.", "error")
        return RedirectResponse("/settings", status_code=303)

    repo.update_settings(
        {
            "timezone": timezone,
            "auto_purge_days": str(days),
            "job_log_retention_days": str(job_days),
        }
    )
    set_display_timezone(timezone)
    deleted_jobs = 0
    if job_days > 0:
        from .maintenance import auto_purge_jobs

        deleted_jobs = auto_purge_jobs(repo, days=job_days)
    get_manager(request).request_purge()
    msg = "Налаштування збережено."
    if deleted_jobs:
        msg += f" Очищено записів журналу: {deleted_jobs}."
    flash(request, msg, "success")
    return RedirectResponse("/settings", status_code=303)



# ----------------------------------------------------------------------
# Accounts
# ----------------------------------------------------------------------
def _blank_account() -> dict[str, Any]:
    return {
        "name": "",
        "email": "",
        "host": "",
        "port": 993,
        "username": "",
        "ssl_mode": "ssl",
        "verify_tls": 1,
        "allow_legacy_tls": 0,
        "sync_enabled": 1,
        "sync_interval_minutes": 60,
        "notes": "",
    }


@router.get("/accounts", response_class=HTMLResponse, name="accounts")
def accounts_page(request: Request):
    accounts = get_repo(request).list_accounts()
    return render(request, "accounts.html", accounts=accounts)


@router.get("/accounts/new", response_class=HTMLResponse, name="account_new")
def account_new_page(request: Request):
    return render(
        request,
        "account_form.html",
        account=_blank_account(),
        is_new=True,
        error=None,
    )


def _parse_account_payload(
    *,
    name: str,
    email: str,
    host: str,
    port: int,
    username: str,
    password: str,
    ssl_mode: str,
    allow_insecure_tls: bool,
    allow_legacy_tls: bool,
    sync_enabled: bool,
    sync_interval_minutes: int,
    notes: str,
    existing: bool,
) -> tuple[dict[str, Any] | None, str | None]:
    name = (name or "").strip()
    email = (email or "").strip()
    host = (host or "").strip()
    username = (username or "").strip()
    notes = (notes or "").strip()
    ssl_mode = (ssl_mode or "ssl").strip()

    if not email or "@" not in email:
        return None, "Вкажіть коректну поштову адресу акаунта."
    if not name:
        name = email
    if not host:
        return None, "Вкажіть IMAP-сервер (ім'я або IP-адресу)."
    if "://" in host or "/" in host:
        return None, "Поле сервера повинно містити лише ім'я або IP, без imap:// та шляху."
    if not username:
        return None, "Вкажіть ім'я користувача IMAP."
    if ssl_mode not in {"ssl", "starttls", "none"}:
        return None, "Невідомий режим TLS."
    if port < 1 or port > 65535:
        return None, "Порт повинен бути в діапазоні 1–65535."
    if sync_interval_minutes < 0:
        return None, "Інтервал синхронізації не може бути від'ємним."
    if not existing and not password:
        return None, "Для нового акаунта потрібен пароль."

    payload: dict[str, Any] = {
        "name": name[:160],
        "email": email[:254],
        "host": host[:255],
        "port": int(port),
        "username": username[:255],
        "ssl_mode": ssl_mode,
        "verify_tls": not allow_insecure_tls,
        "allow_legacy_tls": allow_legacy_tls,
        "sync_enabled": sync_enabled,
        "sync_interval_minutes": max(0, sync_interval_minutes),
        "notes": notes[:4000],
    }
    return payload, None


def _form_account(
    *,
    name: str,
    email: str,
    host: str,
    port: int,
    username: str,
    ssl_mode: str,
    allow_insecure_tls: bool,
    allow_legacy_tls: bool,
    sync_enabled: bool,
    sync_interval_minutes: int,
    notes: str,
) -> dict[str, Any]:
    return {
        "name": name,
        "email": email,
        "host": host,
        "port": port,
        "username": username,
        "ssl_mode": ssl_mode,
        "verify_tls": not allow_insecure_tls,
        "allow_legacy_tls": allow_legacy_tls,
        "sync_enabled": sync_enabled,
        "sync_interval_minutes": sync_interval_minutes,
        "notes": notes,
    }


@router.post("/accounts", name="account_create")
def account_create(
    request: Request,
    name: str = Form(""),
    email: str = Form(""),
    host: str = Form(""),
    port: int = Form(993),
    username: str = Form(""),
    password: str = Form(""),
    ssl_mode: str = Form("ssl"),
    allow_insecure_tls: bool = Form(False),
    allow_legacy_tls: bool = Form(False),
    sync_enabled: bool = Form(False),
    sync_interval_minutes: int = Form(0),
    notes: str = Form(""),
    csrf_token: str = Form(""),
):
    verify_csrf(request, csrf_token)
    repo = get_repo(request)
    storage = get_storage(request)
    cipher = request.app.state.cipher
    payload, error = _parse_account_payload(
        name=name,
        email=email,
        host=host,
        port=port,
        username=username,
        password=password,
        ssl_mode=ssl_mode,
        allow_insecure_tls=allow_insecure_tls,
        allow_legacy_tls=allow_legacy_tls,
        sync_enabled=sync_enabled,
        sync_interval_minutes=sync_interval_minutes,
        notes=notes,
        existing=False,
    )
    if error or payload is None:
        form_account = _form_account(
            name=name,
            email=email,
            host=host,
            port=port,
            username=username,
            ssl_mode=ssl_mode,
            allow_insecure_tls=allow_insecure_tls,
            allow_legacy_tls=allow_legacy_tls,
            sync_enabled=sync_enabled,
            sync_interval_minutes=sync_interval_minutes,
            notes=notes,
        )
        return render(
            request,
            "account_form.html",
            account=form_account,
            is_new=True,
            error=error,
        )
    payload["password_enc"] = cipher.encrypt(password)
    account_id = repo.create_account(payload)
    storage.ensure_account(account_id, payload["name"], payload["email"])
    get_manager(request).wake_scheduler()
    flash(
        request,
        "Акаунт додано. Тепер можна перевірити з'єднання або запустити синхронізацію.",
        "success",
    )
    return RedirectResponse(f"/accounts/{account_id}", status_code=303)


@router.get("/accounts/{account_id}", response_class=HTMLResponse, name="account_detail")
def account_detail(request: Request, account_id: int):
    repo = get_repo(request)
    account = repo.get_account(account_id)
    if not account:
        raise HTTPException(status_code=404, detail="Акаунт не знайдено")
    folders = repo.list_folders(account_id)
    counts = repo.folder_counts(account_id)
    for folder in folders:
        info = counts.get(int(folder["id"]), {})
        folder["message_count"] = info.get("message_count", 0)
        folder["total_size"] = info.get("total_size", 0)
        folder["deleted_count"] = info.get("deleted_count", 0)
        folder["deleted_size"] = info.get("deleted_size", 0)
    jobs = repo.list_account_jobs(account_id, 10)
    manager = get_manager(request)
    sync_running = manager.is_sync_running(account_id)
    export_running = manager.is_export_running(account_id)
    return render(
        request,
        "account_detail.html",
        account=account,
        folders=folders,
        jobs=jobs,
        stats=repo.account_message_stats(account_id),
        sync_running=sync_running,
        check_running=manager.is_check_running(account_id),
        account_busy=sync_running or manager.is_check_running(account_id) or export_running,
    )


@router.get("/accounts/{account_id}/edit", response_class=HTMLResponse, name="account_edit")
def account_edit_page(request: Request, account_id: int):
    account = get_repo(request).get_account(account_id)
    if not account:
        raise HTTPException(status_code=404, detail="Акаунт не знайдено")
    return render(
        request,
        "account_form.html",
        account=account,
        is_new=False,
        error=None,
    )


@router.post("/accounts/{account_id}", name="account_update")
def account_update(
    request: Request,
    account_id: int,
    name: str = Form(""),
    email: str = Form(""),
    host: str = Form(""),
    port: int = Form(993),
    username: str = Form(""),
    password: str = Form(""),
    ssl_mode: str = Form("ssl"),
    allow_insecure_tls: bool = Form(False),
    allow_legacy_tls: bool = Form(False),
    sync_enabled: bool = Form(False),
    sync_interval_minutes: int = Form(0),
    notes: str = Form(""),
    csrf_token: str = Form(""),
):
    verify_csrf(request, csrf_token)
    repo = get_repo(request)
    storage = get_storage(request)
    cipher = request.app.state.cipher
    account = repo.get_account(account_id)
    if not account:
        raise HTTPException(status_code=404, detail="Акаунт не знайдено")
    payload, error = _parse_account_payload(
        name=name,
        email=email,
        host=host,
        port=port,
        username=username,
        password=password,
        ssl_mode=ssl_mode,
        allow_insecure_tls=allow_insecure_tls,
        allow_legacy_tls=allow_legacy_tls,
        sync_enabled=sync_enabled,
        sync_interval_minutes=sync_interval_minutes,
        notes=notes,
        existing=True,
    )
    if error or payload is None:
        form_account = _form_account(
            name=name,
            email=email,
            host=host,
            port=port,
            username=username,
            ssl_mode=ssl_mode,
            allow_insecure_tls=allow_insecure_tls,
            allow_legacy_tls=allow_legacy_tls,
            sync_enabled=sync_enabled,
            sync_interval_minutes=sync_interval_minutes,
            notes=notes,
        )
        form_account["id"] = account_id
        return render(
            request,
            "account_form.html",
            account=form_account,
            is_new=False,
            error=error,
        )
    if password:
        payload["password_enc"] = cipher.encrypt(password)
    repo.update_account(account_id, payload)
    storage.ensure_account(account_id, payload["name"], payload["email"])
    get_manager(request).wake_scheduler()
    flash(request, "Налаштування акаунта збережено.", "success")
    return RedirectResponse(f"/accounts/{account_id}", status_code=303)


@router.post("/accounts/{account_id}/test", name="account_test")
def account_test(request: Request, account_id: int, csrf_token: str = Form("")):
    verify_csrf(request, csrf_token)
    repo = get_repo(request)
    account = repo.get_account(account_id)
    if not account:
        raise HTTPException(status_code=404, detail="Акаунт не знайдено")
    manager = get_manager(request)
    if manager.is_sync_running(account_id):
        flash(request, "Спочатку дочекайтеся завершення синхронізації.", "error")
        return RedirectResponse(f"/accounts/{account_id}", status_code=303)
    job_id = manager.start_test(account_id)
    if not job_id:
        flash(request, "Перевірка вже виконується або сервіс зайнятий.", "error")
        return RedirectResponse(f"/accounts/{account_id}", status_code=303)
    flash(request, "Перевірку з'єднання запущено у фоні.", "success")
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)

@router.post("/accounts/{account_id}/sync", name="account_sync")
def account_sync(request: Request, account_id: int, csrf_token: str = Form("")):
    verify_csrf(request, csrf_token)
    repo = get_repo(request)
    account = repo.get_account(account_id)
    if not account:
        raise HTTPException(status_code=404, detail="Акаунт не знайдено")
    manager = get_manager(request)
    job_id = manager.start_sync(account_id, trigger="manual")
    if not job_id:
        flash(request, "Синхронізація цього акаунта вже виконується.", "error")
        return RedirectResponse(f"/accounts/{account_id}", status_code=303)
    flash(request, "Синхронізацію запущено у фоні.", "success")
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@router.post("/accounts/{account_id}/delete", name="account_delete")
def account_delete(request: Request, account_id: int, csrf_token: str = Form("")):
    verify_csrf(request, csrf_token)
    repo = get_repo(request)
    storage = get_storage(request)
    account = repo.get_account(account_id)
    if not account:
        raise HTTPException(status_code=404, detail="Акаунт не знайдено")
    manager = get_manager(request)
    if manager.is_sync_running(account_id) or manager.is_export_running(account_id):
        flash(
            request,
            "Не можна видалити акаунт, поки для нього виконується синхронізація або експорт.",
            "error",
        )
        return RedirectResponse(f"/accounts/{account_id}", status_code=303)
    try:
        storage.delete_account(account_id)
    except OSError as exc:
        flash(request, f"Не вдалося видалити локальний архів: {exc}", "error")
        return RedirectResponse(f"/accounts/{account_id}", status_code=303)
    repo.delete_account(account_id)
    manager.wake_scheduler()
    flash(request, f"Акаунт «{account['name']}» видалено разом з локальним архівом.", "success")
    return RedirectResponse("/accounts", status_code=303)


def _purge_account(
    request: Request,
    account_id: int,
    *,
    remote_deleted_only: bool,
) -> RedirectResponse:
    repo = get_repo(request)
    storage = get_storage(request)
    account = repo.get_account(account_id)
    if not account:
        raise HTTPException(status_code=404, detail="Акаунт не знайдено")
    manager = get_manager(request)
    if manager.is_sync_running(account_id) or manager.is_export_running(account_id):
        flash(
            request,
            "Не можна очищати архів, поки для акаунта виконується синхронізація або експорт.",
            "error",
        )
        return RedirectResponse(f"/accounts/{account_id}", status_code=303)
    result = purge_messages(
        repo,
        storage,
        account_id,
        remote_deleted_only=remote_deleted_only,
    )
    target = "видалені копії" if remote_deleted_only else "усі локальні листи"
    text = f"Видалено {target}: {result.messages} (обсяг {human_size(result.size)})."
    if result.failed_files:
        text += f" Не вдалося видалити файлів: {result.failed_files}."
    if not remote_deleted_only and result.messages:
        text += " Запустіть синхронізацію, щоб завантажити пошту з сервера заново."
    flash(request, text, "success" if not result.failed_files else "warning")
    return RedirectResponse(f"/accounts/{account_id}", status_code=303)


@router.post(
    "/accounts/{account_id}/purge/remote-deleted",
    name="purge_remote_deleted",
)
def purge_remote_deleted(
    request: Request, account_id: int, csrf_token: str = Form("")
):
    verify_csrf(request, csrf_token)
    return _purge_account(request, account_id, remote_deleted_only=True)


@router.post("/accounts/{account_id}/purge/all", name="purge_all")
def purge_all(request: Request, account_id: int, csrf_token: str = Form("")):
    verify_csrf(request, csrf_token)
    return _purge_account(request, account_id, remote_deleted_only=False)


# ----------------------------------------------------------------------
# Browse messages
# ----------------------------------------------------------------------
@router.get("/accounts/{account_id}/browse", response_class=HTMLResponse, name="browse")
def browse(
    request: Request,
    account_id: int,
    folder_id: int | None = Query(None),
    q: str = Query(""),
    page: int = Query(1, ge=1),
):
    repo = get_repo(request)
    settings = get_settings(request)
    account = repo.get_account(account_id)
    if not account:
        raise HTTPException(status_code=404, detail="Акаунт не знайдено")
    folders = repo.list_folders(account_id)
    counts = repo.folder_counts(account_id)
    for folder in folders:
        info = counts.get(int(folder["id"]), {})
        folder["message_count"] = info.get("message_count", 0)
        folder["total_size"] = info.get("total_size", 0)
        folder["deleted_count"] = info.get("deleted_count", 0)
        folder["deleted_size"] = info.get("deleted_size", 0)
    account_stats = repo.account_message_stats(account_id)
    total_in_account = account_stats["message_count"]

    selected_folder = None
    if folder_id is not None:
        selected_folder = repo.get_folder_by_id(folder_id, account_id)
        if not selected_folder:
            raise HTTPException(status_code=404, detail="Папку не знайдено")

    messages, total = repo.list_messages(
        account_id,
        folder_id=folder_id,
        query=q,
        page=page,
        per_page=settings.page_size,
    )
    for message in messages:
        message["folder_display"] = "/".join(message.get("folder_path_parts") or [])
    pages = max(1, math.ceil(total / settings.page_size))
    accounts = repo.list_accounts()
    other_accounts = [item for item in accounts if int(item["id"]) != account_id]
    target_accounts = [account, *other_accounts]
    return render(
        request,
        "browse.html",
        account=account,
        folders=folders,
        selected_folder=selected_folder,
        messages=messages,
        q=q,
        page=page,
        pages=pages,
        total=total,
        total_in_account=total_in_account,
        target_accounts=target_accounts,
        other_accounts=other_accounts,
    )


@router.get(
    "/accounts/{account_id}/messages/{message_id}",
    response_class=HTMLResponse,
    name="message_detail",
)
def message_detail(request: Request, account_id: int, message_id: int):
    repo = get_repo(request)
    storage = get_storage(request)
    account = repo.get_account(account_id)
    message = repo.get_message(account_id, message_id)
    if not account or not message:
        raise HTTPException(status_code=404, detail="Лист не знайдено")
    try:
        raw = storage.read_message(message["storage_path"])
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    preview = extract_text_preview(raw)
    folder_display = "/".join(message.get("folder_path_parts") or []) or message.get(
        "folder_remote_name", ""
    )
    accounts = repo.list_accounts()
    other_accounts = [item for item in accounts if int(item["id"]) != account_id]
    target_accounts = [account, *other_accounts]
    return render(
        request,
        "message.html",
        account=account,
        message=message,
        preview=preview,
        folder_display=folder_display,
        target_accounts=target_accounts,
        other_accounts=other_accounts,
    )


@router.get(
    "/accounts/{account_id}/messages/{message_id}/download",
    name="message_download",
)
def message_download(request: Request, account_id: int, message_id: int):
    repo = get_repo(request)
    storage = get_storage(request)
    message = repo.get_message(account_id, message_id)
    if not message:
        raise HTTPException(status_code=404, detail="Лист не знайдено")
    try:
        raw = storage.read_message(message["storage_path"])
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    filename = filename_for_subject(message.get("subject"), f"message-{message_id}")
    quoted = urllib.parse.quote(filename)
    headers = {
        "Content-Disposition": f"attachment; filename=\"message.eml\"; filename*=UTF-8''{quoted}"
    }
    return Response(content=raw, media_type="message/rfc822", headers=headers)


# ----------------------------------------------------------------------
# Export
# ----------------------------------------------------------------------
@router.get("/exports", response_class=HTMLResponse, name="exports")
def exports_page(
    request: Request,
    source_account_id: str | None = Query(None),
    target_account_id: str | None = Query(None),
):
    repo = get_repo(request)
    accounts = repo.list_accounts()
    source_id = parse_int(source_account_id, 0) if str(source_account_id or "").strip() else None
    target_id = parse_int(target_account_id, 0) if str(target_account_id or "").strip() else None
    source = repo.get_account(source_id) if source_id and source_id > 0 else None
    target = repo.get_account(target_id) if target_id and target_id > 0 else None
    same_account = bool(source and target and int(source["id"]) == int(target["id"]))
    folders: list[dict[str, Any]] = []
    if source:
        folders = repo.list_folders(int(source["id"]))
        counts = repo.folder_counts(int(source["id"]))
        for folder in folders:
            info = counts.get(int(folder["id"]), {})
            folder["message_count"] = info.get("message_count", 0)
            folder["total_size"] = info.get("total_size", 0)
            folder["deleted_count"] = info.get("deleted_count", 0)
            folder["deleted_size"] = info.get("deleted_size", 0)
    return render(
        request,
        "export.html",
        accounts=accounts,
        source=source,
        target=target,
        same_account=same_account,
        folders=folders,
    )


@router.post("/exports/folders", name="export_folders")
def export_folders(
    request: Request,
    source_account_id: int = Form(...),
    target_account_id: int = Form(...),
    folder_ids: list[int] = Form([]),
    target_prefix: str = Form(""),
    include_deleted: bool = Form(False),
    force: bool = Form(False),
    only_missing: bool = Form(False),
    csrf_token: str = Form(""),
):
    verify_csrf(request, csrf_token)
    repo = get_repo(request)
    target_prefix = target_prefix.strip()
    same_account = int(source_account_id) == int(target_account_id)
    valid_ids = []
    for folder_id in folder_ids:
        folder = repo.get_folder_by_id(folder_id, source_account_id)
        if folder:
            valid_ids.append(folder_id)
    if not valid_ids:
        flash(
            request,
            "Виберіть хоча б одну папку для відновлення." if same_account else "Виберіть хоча б одну папку для експорту.",
            "error",
        )
        return RedirectResponse(
            f"/exports?source_account_id={source_account_id}&target_account_id={target_account_id}",
            status_code=303,
        )
    job_id = get_manager(request).start_export(
        source_account_id,
        target_account_id,
        folder_ids=valid_ids,
        target_prefix=target_prefix,
        include_deleted=include_deleted,
        force=force,
        only_missing=only_missing,
    )
    if not job_id:
        flash(
            request,
            "Не вдалося створити завдання відновлення." if same_account else "Не вдалося створити завдання експорту.",
            "error",
        )
        return RedirectResponse("/exports", status_code=303)
    flash(
        request,
        "Відновлення запущено у фоні." if same_account else "Експорт запущено у фоні.",
        "success",
    )
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@router.post("/exports/messages", name="export_messages")
def export_selected_messages(
    request: Request,
    source_account_id: int = Form(...),
    target_account_id: int = Form(...),
    message_ids: list[int] = Form([]),
    include_deleted: bool = Form(False),
    only_missing: bool = Form(False),
    force: bool = Form(False),
    csrf_token: str = Form(""),
):
    verify_csrf(request, csrf_token)
    repo = get_repo(request)
    same_account = int(source_account_id) == int(target_account_id)
    messages = repo.get_messages_by_ids(source_account_id, message_ids)
    if not messages:
        flash(
            request,
            "Не вибрано жодного листа для відновлення." if same_account else "Не вибрано жодного листа для експорту.",
            "error",
        )
        return RedirectResponse(
            f"/accounts/{source_account_id}/browse", status_code=303
        )
    job_id = get_manager(request).start_export(
        source_account_id,
        target_account_id,
        message_ids=[int(message["id"]) for message in messages],
        include_deleted=include_deleted,
        only_missing=only_missing,
        force=force,
    )
    if not job_id:
        flash(
            request,
            "Не вдалося створити завдання відновлення." if same_account else "Не вдалося створити завдання експорту.",
            "error",
        )
        return RedirectResponse(
            f"/accounts/{source_account_id}/browse", status_code=303
        )
    if same_account:
        flash(request, f"Відновлення {len(messages)} листів запущено у фоні.", "success")
    else:
        flash(request, f"Експорт {len(messages)} листів запущено у фоні.", "success")
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


# ----------------------------------------------------------------------
# Jobs
# ----------------------------------------------------------------------
@router.get("/jobs", response_class=HTMLResponse, name="jobs")
def jobs_page(request: Request, page: int = Query(1, ge=1)):
    repo = get_repo(request)
    settings = get_settings(request)
    per_page = 30
    total = repo.count_jobs()
    jobs = repo.list_jobs(per_page, (page - 1) * per_page)
    pages = max(1, math.ceil(total / per_page))
    return render(request, "jobs.html", jobs=jobs, page=page, pages=pages, total=total)


@router.get("/jobs/{job_id}", response_class=HTMLResponse, name="job_detail")
def job_detail(request: Request, job_id: str):
    repo = get_repo(request)
    job = repo.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Завдання не знайдено")
    source = repo.get_account(job["account_id"]) if job.get("account_id") else None
    target = (
        repo.get_account(job["target_account_id"]) if job.get("target_account_id") else None
    )
    refresh_seconds = 5 if job["status"] in {"queued", "running"} else 0
    return render(
        request,
        "job_detail.html",
        job=job,
        source=source,
        target=target,
        refresh_seconds=refresh_seconds,
    )


@router.post("/jobs/{job_id}/cancel", name="job_cancel")
def job_cancel(request: Request, job_id: str, csrf_token: str = Form("")):
    verify_csrf(request, csrf_token)
    repo = get_repo(request)
    job = repo.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Завдання не знайдено")
    get_manager(request).cancel(job_id)
    flash(request, "Запит на скасування надіслано.", "info")
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)
