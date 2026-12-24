"""Collection, title screening, archive classification, and exclusion policy routes."""

from __future__ import annotations

import re
from collections.abc import Callable

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import Engine

from oa_knowledge.config import Settings
from oa_knowledge.web.status import (
    create_policies_bulk,
    create_policy,
    delete_policy,
    list_policies,
    preview_policy_hits,
    update_title_policy,
)


class OACredentialRequest(BaseModel):
    username: str = Field(min_length=1, max_length=256)
    password: str = Field(min_length=1, max_length=1024, repr=False)


class DoneCollectionRequest(BaseModel):
    operation: str = Field(pattern="^(done_inventory|done_download|done_login|done_review)$")


class TitleOverrideRequest(BaseModel):
    action: str = Field(pattern="^(download|skip|review|inherit)$")
    reason: str = Field(min_length=3, max_length=400)
    folder: str | None = Field(default=None, max_length=220)


class BulkPolicyRequest(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    action: str = "metadata_only"
    scope: str = "title"


class UpdateTitlePolicyRequest(BaseModel):
    pattern: str = Field(min_length=1, max_length=120)


def register_collection_routes(
    router: FastAPI,
    settings: Settings,
    *,
    db_engine: Engine,
    current_collection_settings: Callable[[], Settings],
) -> None:

    @router.get("/api/done-collection")
    def get_done_collection() -> dict:
        from oa_knowledge.done_collection import collection_status

        current = current_collection_settings()
        engine = db_engine if current.database_path == settings.database_path else None
        return collection_status(current, engine=engine)

    @router.post("/api/done-collection/credentials")
    def post_oa_credentials(payload: OACredentialRequest) -> dict:
        raise HTTPException(410, detail="请点击打开浏览器登录，在 OA 登录页输入账号密码并由浏览器保存")

    @router.post("/api/done-collection/start", status_code=202)
    def post_done_collection(payload: DoneCollectionRequest) -> dict:
        from oa_knowledge.done_collection import start_collection

        try:
            current = current_collection_settings()
            engine = db_engine if current.database_path == settings.database_path else None
            return start_collection(current, payload.operation, engine=engine)
        except ValueError as exc:
            raise HTTPException(409, detail=str(exc)) from exc

    @router.post("/api/done-collection/{job_id}/{action}")
    def post_done_collection_control(job_id: int, action: str) -> dict:
        from oa_knowledge.done_collection import control_collection

        try:
            current = current_collection_settings()
            engine = db_engine if current.database_path == settings.database_path else None
            return control_collection(current, job_id, action, engine=engine)
        except ValueError as exc:
            raise HTTPException(409, detail=str(exc)) from exc

    @router.get("/api/title-screening/settings")
    def title_rule_settings() -> dict:
        from oa_knowledge.title_screening import editor_state

        return editor_state(settings, engine=db_engine)

    @router.get("/api/archive-classification/settings")
    def archive_classification_settings() -> dict:
        from oa_knowledge.archive_classification import settings_state

        return settings_state(settings, engine=db_engine)

    @router.post("/api/archive-classification/settings/{operation}")
    def edit_archive_classification(operation: str, payload: dict) -> dict:
        from oa_knowledge.archive_classification import apply_spec

        if operation not in {"preview", "save"}:
            raise HTTPException(status_code=400, detail="unsupported classification operation")
        try:
            return apply_spec(
                settings,
                payload["spec"],
                base_plan_id=int(payload["base_plan_id"]),
                save=operation == "save", engine=db_engine,
            )
        except (ValueError, KeyError, TypeError, re.error) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/archive-classification/{plan_id}/activate")
    def activate_archive_classification(plan_id: int) -> dict:
        from oa_knowledge.archive_classification import activate

        try:
            return activate(settings, plan_id, engine=db_engine)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/title-screening/settings/{operation}")
    def edit_title_rule_settings(operation: str, payload: dict) -> dict:
        from oa_knowledge.title_screening import edit_rules

        if operation not in {"preview", "save"}:
            raise HTTPException(status_code=400, detail="unsupported rule operation")
        try:
            return edit_rules(
                settings,
                int(payload["base_plan_id"]),
                payload["spec"],
                save=operation == "save", engine=db_engine,
            )
        except (ValueError, KeyError, TypeError, re.error) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/title-screening")
    def get_title_screening(
        action: str | None = None,
        query: str = "",
        page: int = Query(1, ge=1),
        plan_id: int | None = None,
        category: str | None = None,
    ) -> dict:
        from oa_knowledge.title_screening import view

        return view(settings, action=action, query=query, page=page, plan_id=plan_id, category=category, engine=db_engine)

    @router.post("/api/title-screening/{plan_id}/activate")
    def activate_title_screening(plan_id: int) -> dict:
        from oa_knowledge.title_screening import set_active

        try:
            return set_active(settings, plan_id, engine=db_engine)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/title-screening/items/{manifest_id}/override")
    def override_title_screening(manifest_id: int, payload: TitleOverrideRequest) -> dict:
        from oa_knowledge.title_screening import override

        try:
            return override(settings, manifest_id, engine=db_engine, **payload.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/title-screening/export.csv")
    def export_title_screening() -> Response:
        from oa_knowledge.title_screening import export_csv

        return Response(
            export_csv(settings, engine=db_engine),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="title-screening.csv"'},
        )

    @router.get("/api/title-screening/items/{manifest_id}/review")
    def get_title_review(manifest_id: int) -> dict:
        from oa_knowledge.title_screening import review_detail

        try:
            return review_detail(settings, manifest_id, engine=db_engine)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/title-screening/publish-index")
    def publish_title_index() -> dict:
        from oa_knowledge.title_screening import publish_confirmed_index

        try:
            return publish_confirmed_index(settings, engine=db_engine)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/policies")
    def get_policies() -> list[dict]:
        return list_policies(settings, engine=db_engine)

    @router.post("/api/policies")
    def post_policy(
        name: str = Query(..., description="Policy name"),
        pattern: str = Query(..., description="Search pattern"),
        action: str = Query("metadata_only", description="Action: skip or metadata_only"),
        scope: str = Query("title", description="Scope: title, sender, category, or full"),
        description: str | None = Query(None, description="Policy description"),
    ) -> dict:
        try:
            return create_policy(settings, name=name, pattern=pattern, action=action, scope=scope, description=description, engine=db_engine)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/policies/bulk")
    def post_policies_bulk(payload: BulkPolicyRequest) -> dict:
        try:
            return create_policies_bulk(
                settings,
                engine=db_engine, text=payload.text,
                action=payload.action,
                scope=payload.scope,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/api/policies/{policy_id}")
    def delete_policy_route(policy_id: int) -> dict:
        result = delete_policy(settings, policy_id=policy_id, engine=db_engine)
        if result is None:
            raise HTTPException(status_code=404, detail="policy not found")
        return result

    @router.put("/api/policies/{policy_id}")
    def update_title_policy_route(policy_id: int, payload: UpdateTitlePolicyRequest) -> dict:
        try:
            result = update_title_policy(settings, policy_id=policy_id, pattern=payload.pattern, engine=db_engine)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if result is None:
            raise HTTPException(status_code=404, detail="policy not found")
        return result

    @router.get("/api/policies/preview")
    def preview_hits(
        pattern: str = Query(..., description="Pattern to preview"),
        scope: str = Query("title", description="Scope: title, sender, or full"),
        limit: int = Query(50, ge=1, le=200, description="Max samples to return"),
    ) -> dict:
        try:
            return preview_policy_hits(settings, pattern=pattern, scope=scope, limit=limit, engine=db_engine)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
