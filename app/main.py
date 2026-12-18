from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from .config import Settings
from .db import Database
from .imap_conn import imap_session
from .jobs import JobManager
from .repository import Repository
from .security import CredentialCipher
from .storage import Storage
from .utils import set_display_timezone
from .web import auth_router, render, router

logger = logging.getLogger("mailmover")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    if not settings.admin_password:
        logger.warning(
            "MAILMOVER_ADMIN_PASSWORD не задано. Вхід у веб-інтерфейс заблоковано."
        )

    db = Database(settings.db_path)
    db.initialize()
    repo = Repository(db)
    set_display_timezone(repo.get_setting("timezone"))
    storage = Storage(settings.data_dir)
    cipher = CredentialCipher(settings.secret_key)
    jobs = JobManager(settings, repo, storage, cipher, client_factory=imap_session)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        jobs.start()
        try:
            yield
        finally:
            jobs.shutdown()

    app = FastAPI(
        title=settings.app_name,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.db = db
    app.state.repo = repo
    app.state.storage = storage
    app.state.cipher = cipher
    app.state.jobs = jobs

    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        session_cookie="mailmover_session",
        max_age=settings.session_max_age,
        same_site="strict",
        https_only=settings.cookie_secure,
    )

    @app.middleware("http")
    async def maintenance_guard(request: Request, call_next):
        jobs_manager = getattr(request.app.state, "jobs", None)
        maintenance_page = HTMLResponse(
            content=(
                "<!doctype html><html lang='uk'><head><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<title>Технічне обслуговування</title>"
                "<style>body{font-family:system-ui,sans-serif;background:#0f172a;color:#e5e7eb;display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0;padding:24px}.card{max-width:720px;background:#111827;border:1px solid #334155;border-radius:14px;padding:28px;box-shadow:0 10px 30px rgba(0,0,0,.35)}h1{margin:0 0 12px;font-size:28px}p{margin:0 0 10px;line-height:1.6;color:#cbd5e1}.muted{color:#94a3b8;font-size:14px}</style>"
                "</head><body><div class='card'><h1>Технічне обслуговування</h1>"
                "<p>MailMover тимчасово недоступний: виконується планове обслуговування бази даних (VACUUM SQLite).</p>"
                "<p>Під час цієї процедури робота з проєктом заблокована, щоб уникнути пошкодження або конфліктів даних. Спробуйте оновити сторінку за кілька хвилин.</p>"
                "<p class='muted'>Якщо це триває надто довго — перевірте журнал сервісу <code>journalctl -u mailmover -f</code>.</p>"
                "</div></body></html>"
            ),
            status_code=503,
            headers={"Retry-After": "120", "Cache-Control": "no-store"},
        )
        if request.url.path.startswith("/static/") or request.url.path == "/favicon.ico":
            return await call_next(request)
        if jobs_manager is None:
            return await call_next(request)
        if not jobs_manager.begin_user_request():
            return maintenance_page
        try:
            return await call_next(request)
        finally:
            jobs_manager.end_user_request()

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
        )
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; object-src 'none'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'self'",
        )
        if settings.cookie_secure:
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        if response.headers.get("content-type", "").startswith("text/html"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    app.mount("/static", StaticFiles(directory=str(settings.static_dir)), name="static")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return FileResponse(
            settings.static_dir / "favicon.ico", media_type="image/x-icon"
        )

    app.include_router(auth_router)
    app.include_router(router)

    @app.get("/health", name="health")
    def health():
        return {"status": "ok" if db.check() else "error"}

    @app.exception_handler(404)
    async def not_found_handler(request: Request, exc: Exception):
        return render(
            request,
            "error.html",
            status_code=404,
            title="404",
            message="Сторінку не знайдено.",
        )

    return app
