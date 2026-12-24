"""Pending notifications, Done archives, Markdown outputs, and knowledge search routes."""

from __future__ import annotations

from typing import Annotated

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Engine

from oa_knowledge.config import Settings
from oa_knowledge.web.console_views import (
    cleanup_eligible_pending,
    cleanup_pending,
    done_archives_list,
    export_done_archives_csv,
    markdown_outputs_list,
    pending_notification_detail,
    pending_notifications_list,
    rebuild_markdown_export,
    retry_done_archive,
    retry_pending_delivery,
    retry_pending_summary,
    sync_pending_occurrence,
)
from oa_knowledge.web.simple_status import _ALLOWED_SIMPLE_STATES


class KnowledgeSearchRequest(BaseModel):
    query: str = Field(default="", max_length=200)
    tag: str = Field(default="", max_length=80)
    category: str = Field(default="", pattern=r"^(SELF|GROUP|EXTERNAL|PUBLICATION|UNKNOWN)?$")
    before: Annotated[int, Field(ge=1, le=(1 << 63) - 1)] | Annotated[
        str, Field(max_length=64, pattern=r"^r-?[0-9]+(\.[0-9]+)?(e[+-]?[0-9]+)?:[1-9][0-9]{0,18}$")
    ] | None = None

    @field_validator("before")
    @classmethod
    def validate_ranked_export_id(cls, value: str | int | None) -> str | int | None:
        from oa_knowledge.web.knowledge_search import validate_search_cursor
        return validate_search_cursor(value)


class DeliveryReconciliationRequest(BaseModel):
    delivery_id: int = Field(gt=0)
    outcome: str = Field(pattern="^(sent|failed)$")
    confirmed: bool = False


class ReviewRuleRequest(BaseModel):
    decision_id: int
    kind: str = Field(pattern="^(issuer_alias|document_prefix)$")
    value: str = Field(min_length=2, max_length=80)


class ManualClassificationRequest(BaseModel):
    content_origin: str = Field(pattern="^(internal|external)$")
    business_category: str | None = Field(default=None, max_length=80)
    canonical_issuer: str | None = Field(default=None, max_length=80)
    reason: str = Field(min_length=3, max_length=400)


def register_workflow_routes(router: FastAPI, settings: Settings, *, db_engine: Engine) -> None:

    @router.get("/api/pending-notifications")
    def get_pending_notifications(
        filter: str | None = Query(None, description="processing|summary_failed|feishu_failed|awaiting_cleanup|cleanup_failed|recent_success"),
        page: int = Query(1, ge=1),
        page_size: int = Query(50, ge=1, le=200),
        query: str | None = Query(None),
    ) -> dict:
        return pending_notifications_list(
            settings,
            filter_kind=filter,
            page=page,
            page_size=page_size,
            query=query,
            engine=db_engine,
        )

    @router.get("/api/pending-notifications/{occurrence_id}")
    def get_pending_notification_detail(occurrence_id: int) -> dict:
        try:
            return pending_notification_detail(settings, occurrence_id, engine=db_engine)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/api/pending-notifications/{occurrence_id}/retry-summary", status_code=202)
    def post_pending_retry_summary(occurrence_id: int) -> dict:
        try:
            return retry_pending_summary(settings, occurrence_id, engine=db_engine)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/api/pending-notifications/{occurrence_id}/retry-delivery", status_code=202)
    def post_pending_retry_delivery(occurrence_id: int) -> dict:
        try:
            return retry_pending_delivery(settings, occurrence_id, engine=db_engine)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/api/pending-notifications/{occurrence_id}/cleanup", status_code=202)
    def post_pending_cleanup(occurrence_id: int, payload: dict | None = None) -> dict:
        force = bool((payload or {}).get("force"))
        try:
            return cleanup_pending(settings, occurrence_id, force=force, engine=db_engine)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/pending-notifications/{occurrence_id}/reconcile-delivery")
    def post_pending_reconciliation(occurrence_id: int, payload: DeliveryReconciliationRequest) -> dict:
        from oa_knowledge.web.console_views import reconcile_pending_delivery

        try:
            return reconcile_pending_delivery(settings, occurrence_id, engine=db_engine, **payload.model_dump())
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/api/pending-notifications/cleanup-eligible", status_code=202)
    def post_pending_cleanup_eligible() -> dict:
        try:
            return cleanup_eligible_pending(settings, engine=db_engine)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/pending-notifications/{occurrence_id}/sync-oa", status_code=202)
    def post_pending_sync_oa(occurrence_id: int) -> dict:
        try:
            return sync_pending_occurrence(settings, occurrence_id, engine=db_engine)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/api/done-archives")
    def get_done_archives(
        page: int = Query(1, ge=1),
        page_size: int = Query(50, ge=1, le=200),
        query: str | None = Query(None),
        archive_status: str | None = Query(None),
        markdown_status: str | None = Query(None),
        handoff_status: str | None = Query(None),
        simple_status: str | None = Query(None),
        attachment_review: str | None = Query(None),
    ) -> dict:
        if simple_status is not None and simple_status not in _ALLOWED_SIMPLE_STATES:
            raise HTTPException(status_code=422, detail=f"unsupported simple_status: {simple_status}")
        if attachment_review is not None and attachment_review != "no_attachment":
            raise HTTPException(status_code=422, detail=f"unsupported attachment_review: {attachment_review}")
        return done_archives_list(
            settings,
            page=page,
            page_size=page_size,
            query=query,
            archive_status=archive_status,
            markdown_status=markdown_status,
            handoff_status=handoff_status,
            simple_status=simple_status,
            attachment_review=attachment_review,
            engine=db_engine,
        )

    @router.get("/api/done-archives/export.csv")
    def get_done_archives_csv(
        query: str | None = Query(None),
        simple_status: str | None = Query(None),
        attachment_review: str | None = Query(None),
    ) -> Response:
        if simple_status is not None and simple_status not in _ALLOWED_SIMPLE_STATES:
            raise HTTPException(status_code=422, detail=f"unsupported simple_status: {simple_status}")
        if attachment_review is not None and attachment_review != "no_attachment":
            raise HTTPException(status_code=422, detail=f"unsupported attachment_review: {attachment_review}")
        content = export_done_archives_csv(
            settings, engine=db_engine,
            query=query,
            simple_status=simple_status,
            attachment_review=attachment_review,
        )
        return Response(
            content=content,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="oaradar-done-archives.csv"'},
        )

    @router.post("/api/markdown-search")
    def post_knowledge_search(body: KnowledgeSearchRequest) -> dict:
        from oa_knowledge.web.knowledge_search import search_knowledge

        if not any((body.query.strip(), body.tag.strip(), body.category)):
            raise HTTPException(422, "请输入正文关键词、来源或标签")
        page = search_knowledge(
            settings,
            query=body.query.strip(),
            tag=body.tag.strip(),
            category=body.category,
            before=body.before,
            engine=db_engine,
        )
        for item in page["items"]:
            for key in ("id", "item_id"):
                if item[key] > (1 << 53) - 1:
                    item[key] = str(item[key])
        return page

    @router.get("/api/markdown-outputs")
    def get_markdown_outputs(
        page: int = Query(1, ge=1),
        page_size: int = Query(50, ge=1, le=200),
        query: str | None = Query(None),
        status: str | None = Query(None),
        category: str | None = Query(None, max_length=80),
        issuer: str | None = Query(None, max_length=80),
    ) -> dict:
        from oa_knowledge.web.workflow_views import DELIVERY_LABELS

        if status and status not in DELIVERY_LABELS:
            raise HTTPException(status_code=422, detail="unsupported Markdown status")
        return markdown_outputs_list(
            settings,
            page=page,
            page_size=page_size,
            query=query,
            status=status,
            category=category,
            issuer=issuer,
            engine=db_engine,
        )

    @router.get("/api/done-archives/{manifest_id}")
    def get_done_detail(manifest_id: int) -> dict:
        from oa_knowledge.web.workflow_views import done_archive_detail

        try:
            return done_archive_detail(settings, manifest_id, engine=db_engine)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc

    @router.get("/api/markdown-outputs/items/{item_id}")
    def get_markdown_item(item_id: int) -> dict:
        from oa_knowledge.web.workflow_views import markdown_item_detail

        try:
            return markdown_item_detail(settings, item_id, engine=db_engine)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc

    @router.post("/api/markdown-outputs/items/{item_id}/classification", status_code=202)
    def set_item_classification(item_id: int, body: ManualClassificationRequest) -> dict:
        from oa_knowledge.web.workflow_views import update_item_classification

        try:
            return update_item_classification(settings, item_id, engine=db_engine, **body.model_dump())
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/api/markdown-outputs/items/{item_id}/classification/rule")
    def promote_review_rule(item_id: int, body: ReviewRuleRequest) -> dict:
        from sqlalchemy.orm import Session
        from oa_knowledge.classification.private_config import save_review_rule
        from oa_knowledge.db.engine import begin_immediate
        from oa_knowledge.db.models import ClassificationDecision, OAItem

        with Session(db_engine) as session:
            begin_immediate(session)
            item = session.get(OAItem, item_id)
            decision = session.get(ClassificationDecision, body.decision_id)
            if (item is None or decision is None or decision.oa_item_key != item.oa_item_key
                    or not decision.is_current or not decision.manual_locked
                    or decision.content_origin != "external" or not decision.canonical_issuer):
                raise HTTPException(409, "请先确认本事项的外部发文单位")
            if settings.classification_private_dir is None:
                raise HTTPException(409, "分类私有配置不可用")
            try:
                save_review_rule(settings.classification_private_dir, body.kind, body.value, decision.canonical_issuer)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
        return {"saved": True}

    @router.post("/api/markdown-outputs/items/{item_id}/retry", status_code=202)
    def retry_markdown_item(item_id: int) -> dict:
        from oa_knowledge.web.workflow_views import retry_markdown_item as _retry_markdown_item

        try:
            return _retry_markdown_item(settings, item_id, engine=db_engine)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.get("/api/markdown-outputs/documents/{export_id}/content")
    def get_markdown_content(export_id: int) -> dict:
        from oa_knowledge.web.workflow_views import markdown_document_path

        try:
            path = markdown_document_path(settings, export_id, engine=db_engine)
            with path.open("r", encoding="utf-8", errors="replace") as stream:
                text = stream.read(200_001)
            return {"text": text[:200_000], "truncated": len(text) > 200_000}
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (ValueError, OSError) as exc:
            raise HTTPException(400, "无法安全读取该 Markdown 文件") from exc

    @router.get("/api/markdown-outputs/documents/{export_id}/download")
    def download_markdown(export_id: int):
        from oa_knowledge.web.workflow_views import markdown_document_path

        try:
            path = markdown_document_path(settings, export_id, engine=db_engine)
            return FileResponse(path, media_type="text/markdown", filename=path.name)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (ValueError, OSError) as exc:
            raise HTTPException(400, "无法安全读取该 Markdown 文件") from exc

    @router.get("/api/done-archives/files/{file_id}/download")
    def download_original(file_id: int):
        from oa_knowledge.web.workflow_views import archived_document_path

        try:
            path, name = archived_document_path(settings, file_id, engine=db_engine)
            return FileResponse(path, media_type="application/octet-stream", filename=name)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (ValueError, OSError) as exc:
            raise HTTPException(400, "无法安全读取该原件") from exc

    @router.post("/api/done-archives/{manifest_id}/retry-archive", status_code=202)
    def post_done_archive_retry(manifest_id: int) -> dict:
        try:
            return retry_done_archive(settings, manifest_id, engine=db_engine)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/api/markdown-outputs/{export_id}/rebuild", status_code=202)
    def post_markdown_rebuild(export_id: int) -> dict:
        try:
            return rebuild_markdown_export(settings, export_id, engine=db_engine)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
