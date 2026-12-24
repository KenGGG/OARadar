from __future__ import annotations

import os
import secrets
import weakref
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from oa_knowledge.config import Settings, load_settings
from oa_knowledge.db.engine import create_db_engine
from oa_knowledge.web.routers import (
    register_collection_routes,
    register_overview_routes,
    register_settings_routes,
    register_workflow_routes,
)

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
RETIRED_API_PREFIXES = (
    "/api/audits",
    "/api/lifecycle",
    "/api/knowledge",
    "/api/data-governance",
    "/api/maintenance",
    "/api/system/provider-settings",
    "/api/items",
    "/api/manifest",
    "/api/batches",
    "/api/backfill",
    "/api/notifications",
    "/api/jobs",
    "/api/events",
    "/api/discovery-jobs",
    "/api/reviews",
)
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; font-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


def create_web_app(settings: Settings, config_path: Path | None = None) -> FastAPI:
    """Build the read-only OA management console.

    Trust boundary: this app is only ever meant to be reached over a loopback
    address (``WebConfig.loopback_only`` enforces ``127.0.0.1`` / ``::1`` /
    ``localhost``) and ``local_security`` rejects any non-loopback ``Host`` header.
    Because the console is served over plain HTTP on loopback by design, the
    session/CSRF cookies intentionally keep ``secure=False`` — flipping them on
    would stop browsers from ever sending the cookies over ``http://127.0.0.1``.
    Operators who front the console with TLS should set ``secure=True`` /
    ``https_only=True`` here. Defense-in-depth for multi-user hosts is provided by
    the optional bootstrap-token gate (``web.require_auth``), below.
    """
    if not settings.database_path.exists():
        raise RuntimeError("database not initialized; run 'oa init' first")
    secret = _load_or_create_session_secret(settings.runtime_root)
    bootstrap_token = _load_or_create_bootstrap_token(settings.runtime_root)
    db_engine = create_db_engine(settings.database_path)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            db_engine.dispose()

    app = FastAPI(
        title="OA Knowledge Hub",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.bootstrap_token = bootstrap_token
    app.state.db_engine = db_engine
    app.state.status_generation = 0
    weakref.finalize(app, db_engine.dispose)

    from oa_knowledge.archive_classification import CLASSIFIER_REVISION
    from oa_knowledge.code_revision import package_fingerprint
    from oa_knowledge.source_library import CLASSIFIER_IMPLEMENTATION_SHA256

    runtime_code = {
        "classifier_revision": CLASSIFIER_REVISION,
        "classifier_implementation_sha256": CLASSIFIER_IMPLEMENTATION_SHA256,
        "loaded_code_sha256": package_fingerprint(),
    }

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        # Validation errors must not echo submitted OA credentials back to the client.
        if request.url.path == "/api/done-collection/credentials":
            return JSONResponse({"detail": "用户名或密码格式无效"}, status_code=422)
        return await request_validation_exception_handler(request, exc)

    def current_collection_settings() -> Settings:
        if config_path is None:
            return settings
        updated = load_settings(config_path)
        # A running worker and its web console must refer to the same archive.
        # Adopt a new archive and its browser configuration together on restart.
        if (updated.database_path != settings.database_path or updated.data_root != settings.data_root
                or updated.runtime_root != settings.runtime_root or updated.cache_root != settings.cache_root):
            return settings
        return updated

    @app.middleware("http")
    async def local_security(request: Request, call_next):
        host = request.url.hostname
        if host not in {"127.0.0.1", "localhost", "::1", "testserver"}:
            return JSONResponse({"detail": "loopback host required"}, status_code=400)
        origin = request.headers.get("origin")
        if origin and origin not in _allowed_origins(settings):
            return JSONResponse({"detail": "cross-origin request rejected"}, status_code=403)
        if request.url.path.startswith(RETIRED_API_PREFIXES):
            return JSONResponse({"detail": "API route not found"}, status_code=404)
        # Optional bootstrap-token gate: when enabled, every /api/* call (except the
        # two auth endpoints themselves) must carry the session established by
        # POST /api/auth/login. The frontend root and static assets stay open so the
        # login page can load.
        if settings.web.require_auth and request.url.path.startswith("/api/") and request.url.path not in {
            "/api/auth/login",
            "/api/auth/status",
        }:
            if not request.session.get("authenticated"):
                return JSONResponse({"detail": "authentication required"}, status_code=401)
        if request.url.path.startswith("/api/") and request.method not in SAFE_METHODS:
            csrf_cookie = request.cookies.get("oa_csrf")
            csrf_header = request.headers.get("x-csrf-token")
            if not csrf_cookie or not secrets.compare_digest(csrf_cookie, csrf_header or ""):
                return JSONResponse({"detail": "CSRF validation failed"}, status_code=403)
        response = await call_next(request)
        if request.method not in SAFE_METHODS and request.url.path != '/api/markdown-search' and response.status_code < 400:
            app.state.status_generation += 1
        for name, value in SECURITY_HEADERS.items():
            response.headers[name] = value
        if "oa_csrf" not in request.cookies:
            response.set_cookie(
                "oa_csrf",
                secrets.token_urlsafe(32),
                httponly=False,
                samesite="strict",
                secure=False,
                max_age=8 * 60 * 60,
            )
        return response

    register_overview_routes(
        app,
        settings,
        db_engine=db_engine,
        current_collection_settings=current_collection_settings,
        runtime_code=runtime_code,
    )
    register_collection_routes(
        app,
        settings,
        db_engine=db_engine,
        current_collection_settings=current_collection_settings,
    )
    register_workflow_routes(app, settings, db_engine=db_engine)
    register_settings_routes(app, settings, config_path=config_path, db_engine=db_engine)

    static_dir = Path(__file__).with_name("static")
    assets_dir = static_dir / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def frontend(path: str):
        # Unmatched API routes must return JSON, never the SPA fallback HTML.
        if path.startswith("api/"):
            raise HTTPException(status_code=404, detail="API route not found")
        index = static_dir / "index.html"
        if not index.is_file():
            raise HTTPException(status_code=503, detail="Web frontend has not been built")
        return FileResponse(index)

    # Registered last so it is the outermost middleware: it populates
    # ``request.session`` (used by the auth gate in ``local_security``) before any
    # downstream middleware or route handler runs.
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret,
        session_cookie="oa_local_session",
        same_site="strict",
        https_only=False,
        max_age=8 * 60 * 60,
    )

    return app


def _allowed_origins(settings: Settings) -> set[str]:
    return {
        f"http://127.0.0.1:{settings.web.port}",
        f"http://localhost:{settings.web.port}",
        f"http://[::1]:{settings.web.port}",
    }


def _load_or_create_session_secret(runtime: Path) -> str:
    runtime.mkdir(parents=True, exist_ok=True)
    os.chmod(runtime, 0o700)
    path = runtime / "web-session.key"
    if not path.exists():
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="ascii") as stream:
            stream.write(secrets.token_urlsafe(48))
    os.chmod(path, 0o600)
    return path.read_text(encoding="ascii").strip()


def _load_or_create_bootstrap_token(runtime: Path) -> str:
    """One-time provisioning credential printed to the launching user's terminal.

    Any local process that can read this file (owner-only, mode 0600) may exchange
    it for a session via ``POST /api/auth/login``. The web console is bound to a
    loopback address (see ``WebConfig.loopback_only``) and rejects non-loopback
    ``Host`` headers, so the token only matters for processes already on the same
    host. Treat it like a Jupyter notebook token: shown once at startup, paste it
    into the console login screen.
    """
    runtime.mkdir(parents=True, exist_ok=True)
    os.chmod(runtime, 0o700)
    path = runtime / "web-bootstrap.token"
    if not path.exists():
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="ascii") as stream:
            stream.write(secrets.token_urlsafe(32))
    os.chmod(path, 0o600)
    return path.read_text(encoding="ascii").strip()
