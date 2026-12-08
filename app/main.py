from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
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
