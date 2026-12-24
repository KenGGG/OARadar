"""Settings and scheduled-sync routes."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from sqlalchemy import Engine

from oa_knowledge.config import Settings, load_settings
from oa_knowledge.web.console_views import settings_view, update_settings
from oa_knowledge.web.schedule_views import (
    schedule_control,
    schedule_job_status,
    schedule_status,
    trigger_schedule_run,
)


def register_settings_routes(
    router: FastAPI,
    settings: Settings,
    *,
    config_path: Path | None,
    db_engine: Engine,
) -> None:

    @router.get("/api/settings")
    def get_settings() -> dict:
        current = load_settings(config_path) if config_path else settings
        return {**settings_view(current), "restart_required": current != settings}

    @router.patch("/api/settings")
    def patch_settings(payload: dict) -> dict:
        try:
            return update_settings(config_path, payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/schedule/status")
    def get_schedule_status(limit: int = Query(10, ge=1, le=100)) -> dict:
        try:
            return schedule_status(settings, limit=limit, engine=db_engine)
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=503, detail=f"schedule status unavailable: {exc}") from exc

    @router.post("/api/schedule/hourly", status_code=202)
    def post_schedule_hourly() -> dict:
        try:
            return trigger_schedule_run(settings, "hourly", config_path=config_path, engine=db_engine)
        except (OSError, RuntimeError) as exc:
            raise HTTPException(status_code=503, detail="could not start hourly scan") from exc

    @router.post("/api/schedule/nightly", status_code=202)
    def post_schedule_nightly() -> dict:
        try:
            return trigger_schedule_run(settings, "nightly", config_path=config_path, engine=db_engine)
        except (OSError, RuntimeError) as exc:
            raise HTTPException(status_code=503, detail="could not start nightly sync") from exc

    @router.get("/api/schedule/job/{job_id}")
    def get_schedule_job(job_id: int) -> dict:
        try:
            return schedule_job_status(settings, job_id, engine=db_engine)
        except (OSError, RuntimeError) as exc:
            raise HTTPException(status_code=503, detail="schedule job status unavailable") from exc

    @router.post("/api/schedule/control")
    def post_schedule_control(payload: dict) -> dict:
        action = payload.get("action") if isinstance(payload, dict) else None
        try:
            result = schedule_control(settings, action)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (OSError, RuntimeError) as exc:
            raise HTTPException(status_code=503, detail="schedule control failed") from exc
        if not result.get("ok"):
            raise HTTPException(status_code=409, detail=result.get("detail", "schedule control failed"))
        return result
