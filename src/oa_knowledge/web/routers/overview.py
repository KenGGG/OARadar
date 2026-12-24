"""Overview, authentication, health, and online-audit routes."""

from __future__ import annotations

import secrets
from time import monotonic
from collections.abc import Callable

from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import Engine

from oa_knowledge.config import Settings
from oa_knowledge.web.console_views import build_dashboard
from oa_knowledge.web.simple_status import simple_status
from oa_knowledge.web.status import dashboard_status


class AuthLoginRequest(BaseModel):
    token: str = Field(min_length=1, max_length=200)


def register_overview_routes(
    router: FastAPI,
    settings: Settings,
    *,
    db_engine: Engine,
    current_collection_settings: Callable[[], Settings],
    runtime_code: dict[str, str],
) -> None:

    @router.get("/api/status")
    def get_status() -> dict:
        try:
            return dashboard_status(settings, engine=db_engine)
        except (OSError, RuntimeError) as exc:
            raise HTTPException(status_code=503, detail="local status unavailable") from exc

    @router.get("/api/auth/status")
    def auth_status(request: Request) -> dict:
        return {
            "required": settings.web.require_auth,
            "authenticated": bool(request.session.get("authenticated")),
        }

    @router.post("/api/auth/login", status_code=204)
    def auth_login(request: Request, payload: AuthLoginRequest) -> None:
        expected = request.app.state.bootstrap_token
        if not secrets.compare_digest(payload.token, expected):
            raise HTTPException(status_code=401, detail="invalid bootstrap token")
        request.session["authenticated"] = True

    @router.get("/api/overview/online-audit")
    def get_online_audit(
        item_page: int = Query(1, ge=1),
        item_page_size: int = Query(50, ge=10, le=200),
        item_filter: str = Query("all", pattern="^(all|review|access_failed|missing_download|local_aligned|historical_retained)$"),
    ) -> dict:
        from oa_knowledge.online_audit import audit_view

        return audit_view(
            settings,
            item_page=item_page,
            item_page_size=item_page_size,
            item_filter=item_filter,
            include_related=False, engine=db_engine,
        )

    @router.post("/api/overview/online-audit/{run_id}/resume")
    def post_online_audit_resume(run_id: int) -> dict:
        from oa_knowledge.online_audit import resume_audit

        try:
            return resume_audit(settings, run_id, engine=db_engine)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.get("/api/dashboard")
    def get_dashboard() -> dict:
        try:
            return build_dashboard(settings, engine=db_engine)
        except (OSError, RuntimeError) as exc:
            raise HTTPException(status_code=503, detail=f"dashboard unavailable: {exc}") from exc

    @router.get("/api/service-health")
    def get_service_health() -> dict:
        from oa_knowledge.web.service_health import service_health

        return {**service_health(current_collection_settings()), "server_code": dict(runtime_code)}

    cached_status = None

    @router.get("/api/simple-status")
    def get_simple_status() -> dict:
        nonlocal cached_status
        generation = router.state.status_generation
        cached = cached_status
        if cached is not None and cached[0] == generation and monotonic() < cached[1]:
            return cached[2]
        try:
            payload = simple_status(settings, engine=db_engine)
            cached_status = (generation, monotonic() + 2.0, payload)
            return payload
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=503, detail=f"simple status unavailable: {exc}") from exc
