from __future__ import annotations

import hashlib
import re
from pathlib import Path
from urllib.parse import urljoin

from sqlalchemy import select
from sqlalchemy.orm import Session

from oa_knowledge.archive.naming import validate_relative_path
from oa_knowledge.db.models import ArchivedFile
from oa_knowledge.source_roles import MARKDOWN_SOURCE_ROLES


def _oa_detail_url(base_url: str, detail_link: str) -> str:
    """Resolve OA links whose leading slash is relative to the /seeyon app."""
    if detail_link.startswith("/seeyon/"):
        return urljoin(f"{base_url.rstrip('/')}/", detail_link.lstrip("/"))
    if detail_link.startswith("/"):
        return f"{base_url.rstrip('/')}/seeyon{detail_link}"
    return urljoin(f"{base_url.rstrip('/')}/seeyon/", detail_link)


def verified_attachment_resolver(engine, data_root: Path):
    """Return a process-local resolver that safely reuses verified OA attachment bytes."""
    cache: dict[str, tuple[bytes | None, str | None] | None] = {}

    def resolve(attachment_key: str) -> tuple[bytes | None, str | None] | None:
        if attachment_key in cache:
            return cache[attachment_key]
        with Session(engine) as session:
            candidates = session.scalars(
                select(ArchivedFile).where(
                    ArchivedFile.attachment_key == attachment_key,
                    ArchivedFile.download_status == "verified",
                    ArchivedFile.local_relpath.is_not(None),
                    ArchivedFile.sha256.is_not(None),
                    ArchivedFile.file_role.in_(MARKDOWN_SOURCE_ROLES),
                ).order_by(ArchivedFile.id.desc()).limit(3)
            ).all()
        for candidate in candidates:
            try:
                relative = validate_relative_path(candidate.local_relpath or "")
                path = data_root.joinpath(*relative.parts)
                if not path.is_file() or path.stat().st_size != candidate.size_bytes:
                    continue
                content = path.read_bytes()
                if hashlib.sha256(content).hexdigest() != candidate.sha256:
                    continue
                result = (content, candidate.mime_type)
                cache[attachment_key] = result
                return result
            except (OSError, ValueError):
                continue
        cache[attachment_key] = None
        return None

    return resolve


def _sanitize_operational_error(exc: Exception) -> str:
    value = f"{type(exc).__name__}: {exc}"
    value = re.sub(r"(?im)^\s*-\s*(?:cookie|authorization|proxy-authorization):.*$", "  - [credential header redacted]", value)
    value = re.sub(r"(?i)(?:JSESSIONID|token|password|passwd|secret)=([^;&\s]+)", lambda m: m.group(0).split("=", 1)[0] + "=[redacted]", value)
    return value[:1000]


class SystemicBrowserClosedError(RuntimeError):
    """The browser process vanished; later items were not attempted."""


def is_systemic_browser_closed(exc: Exception) -> bool:
    """Recognize Playwright closure errors without importing its optional type."""
    value = f"{type(exc).__name__}: {exc}".lower()
    return "targetclosed" in value or "target page, context or browser has been closed" in value


def _attachment_failure_summary(capture) -> str:
    failures = [
        _sanitize_operational_error(RuntimeError(str(issue.get("error")))) for issue in capture.capture_issues
        if issue.get("kind") == "attachment_download_failed" and issue.get("error")
    ]
    return "; ".join(dict.fromkeys(failures))[:1000] or "attachment verification failed"
