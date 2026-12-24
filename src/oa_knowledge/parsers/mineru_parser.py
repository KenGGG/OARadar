"""MinerU local API adapter with validated, atomic artifact extraction."""

from __future__ import annotations

import hashlib
import html
import mimetypes
import re
import shutil
import tempfile
import time
import zipfile
from io import BytesIO
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urljoin, urlsplit
from uuid import uuid4

import httpx

from oa_knowledge.config import Settings
from oa_knowledge.parsers.quality import assess_quality
from oa_knowledge.parsers.router import ParseResult


class MineruResponseError(RuntimeError):
    """MinerU returned a response that cannot be published safely."""


def _transport_for_settings(settings: Settings) -> httpx.BaseTransport | None:
    """Test seam for a local HTTP transport."""
    return None


def _client(settings: Settings, *, health: bool = False) -> httpx.Client:
    cfg = settings.mineru
    timeout = httpx.Timeout(
        cfg.health_timeout_seconds if health else cfg.read_timeout_seconds,
        connect=cfg.connect_timeout_seconds,
    )
    return httpx.Client(
        base_url=cfg.api_url,
        timeout=timeout,
        transport=_transport_for_settings(settings),
        follow_redirects=False,
        trust_env=False,
    )


def _health_payload(settings: Settings, *, attempts: int = 1) -> dict:
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            with _client(settings, health=True) as client:
                response = client.get("/v1/health")
                response.raise_for_status()
                payload = response.json()
            break
        except (httpx.HTTPError, ValueError) as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(min(2**attempt, 2))
    else:
        raise MineruResponseError(
            f"MinerU health check failed: {last_error}"
        ) from last_error
    if not isinstance(payload, dict):
        raise MineruResponseError("MinerU health check returned an invalid payload")
    return payload


def mineru_available(settings: Settings) -> bool:
    if not settings.mineru.enabled:
        return False
    if settings.mineru.on_demand:
        from .mineru_runtime import python_path
        return python_path().is_file()
    try:
        _health_payload(settings)
    except MineruResponseError:
        return False
    return True


def mineru_engine_version(settings: Settings) -> str:
    """Return the local MinerU protocol/version used in a parse cache identity."""
    if settings.mineru.on_demand:
        from .mineru_runtime import installed_version
        return installed_version()
    health = _health_payload(settings)
    return str(health.get("version") or "api-v1")


def _validate_member(name: str) -> PurePosixPath:
    member = PurePosixPath(name.replace("\\", "/"))
    if member.is_absolute() or ".." in member.parts or not member.parts or any(":" in part for part in member.parts):
        raise MineruResponseError(f"unsafe ZIP entry: {name}")
    return member


_OCR_CROP = re.compile(r"page_[0-9]+_(?:table|chart|image)_[0-9]+\.jpg", re.IGNORECASE)


def markdown_crop_names(body: str) -> set[str]:
    """Include image links, reference definitions, HTML and plain filename mentions."""
    return {name.casefold() for name in _OCR_CROP.findall(html.unescape(unquote(body)))}


def unused_ocr_crop(relative: PurePosixPath, mentioned: set[str]) -> bool:
    return (relative.parent == PurePosixPath("images")
            and bool(_OCR_CROP.fullmatch(relative.name))
            and relative.name.casefold() not in mentioned)


def _extract_mineru_zip(payload: bytes, destination: Path) -> Path:
    """Validate every member before extracting and return the main Markdown path."""
    try:
        with zipfile.ZipFile(BytesIO(payload)) as archive:
            members = [
                (info, _validate_member(info.filename)) for info in archive.infolist()
            ]
            markdown = sorted(
                (
                    path
                    for info, path in members
                    if not info.is_dir() and path.suffix.lower() == ".md"
                ),
                key=lambda path: (len(path.parts), path.as_posix()),
            )
            if not markdown:
                raise MineruResponseError("MinerU ZIP contains no Markdown result")
            mentioned = set()
            for info, relative in members:
                if relative.suffix.lower() == ".md" and not info.is_dir():
                    mentioned.update(markdown_crop_names(archive.read(info).decode("utf-8", errors="replace")))
            destination.mkdir(parents=True, exist_ok=True)
            for info, relative in members:
                target = destination.joinpath(*relative.parts)
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if relative == PurePosixPath("model_output.json") or unused_ocr_crop(relative, mentioned):
                    # Validate the CRC even for regenerable OCR intermediates.
                    with archive.open(info) as source:
                        while source.read(1024 * 1024):
                            pass
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)
    except zipfile.BadZipFile as exc:
        raise MineruResponseError("MinerU returned a damaged ZIP archive") from exc
    selected = destination.joinpath(*markdown[0].parts)
    try:
        if not selected.read_text(encoding="utf-8").strip():
            raise MineruResponseError(
                "MinerU ZIP contains no non-empty Markdown result"
            )
    except UnicodeError as exc:
        raise MineruResponseError("MinerU Markdown is not valid UTF-8") from exc
    return selected


def _json_response(response: httpx.Response) -> dict:
    response.raise_for_status()
    try:
        payload = response.json()
    except ValueError as exc:
        raise MineruResponseError("MinerU returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise MineruResponseError("MinerU returned an invalid object")
    return payload


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise MineruResponseError("MinerU returned a missing resource identifier")
    return quote(value, safe="")


def _local_upload_url(base: str, target: str) -> str:
    resolved = urljoin(base + "/", target)
    def origin(url: str) -> tuple:
        parsed = urlsplit(url)
        return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
    if origin(base) != origin(resolved) or urlsplit(resolved).username or urlsplit(resolved).password:
        raise MineruResponseError("MinerU upload must remain on the configured local origin")
    return resolved


def _request_parse(
    file_path: Path, settings: Settings, *, parse_method: str = "auto"
) -> httpx.Response:
    # V1 jobs are asynchronous. Never replay job submission after a disconnect:
    # the service may already have accepted it.
    deadline = time.monotonic() + settings.mineru.read_timeout_seconds
    from oa_knowledge.parsers.format_router import detect_format
    detected = detect_format(file_path)
    upload_name = file_path.name
    if detected.status_code == "parseable" and file_path.suffix.lower() != "." + detected.actual_file_type:
        # OA size decorations are display metadata. Keep the protected original
        # intact, but give the local parser a filename with its actual format.
        upload_name = file_path.stem + "." + detected.actual_file_type
    with _client(settings) as client:
        with file_path.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        upload = _json_response(client.post("/v1/uploads", json={
            "filename": upload_name, "bytes": file_path.stat().st_size,
            "mime_type": mimetypes.guess_type(upload_name)[0] or "application/octet-stream",
            "purpose": "parse", "sha256sum": digest,
        }))
        upload_id = _identifier(upload.get("id"))
        if upload.get("status") == "pending":
            target = upload.get("upload_url")
            if not isinstance(target, str) or not target:
                raise MineruResponseError("MinerU returned no upload URL")
            target = _local_upload_url(settings.mineru.api_url, target)
            if upload.get("upload_method", "PUT") != "PUT":
                raise MineruResponseError("MinerU returned an unsupported upload method")
            with file_path.open("rb") as source:
                client.put(target, content=source, headers=upload.get("upload_headers") or {}).raise_for_status()
            upload = _json_response(client.post(f"/v1/uploads/{upload_id}/complete"))
        if upload.get("status") != "completed":
            raise MineruResponseError("MinerU upload did not complete")
        file_id = _identifier(upload.get("file", {}).get("id"))
        job = _json_response(client.post("/v1/parse/jobs", json={
            "files": [{"source": {"type": "file_id", "file_id": file_id}}],
            "tier": settings.mineru.tier, "ocr_mode": parse_method, "output_formats": ["zip"],
        }))
        job_id = _identifier(job.get("job_id"))
        while job.get("status") in {"queued", "running"}:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MineruResponseError(f"MinerU job {job_id} exceeded the polling deadline")
            time.sleep(min(1, remaining))
            try:
                job = _json_response(client.get(f"/v1/parse/jobs/{job_id}", timeout=min(30, remaining)))
            except httpx.TransportError:
                # Polling is read-only and safe to resume after a transient
                # disconnect; retain the existing job rather than resubmit.
                continue
        if job.get("status") != "completed":
            raise MineruResponseError(f"MinerU job ended as {job.get('status')}")
        files = job.get("files")
        if not isinstance(files, list) or len(files) != 1 or files[0].get("status") != "completed":
            raise MineruResponseError("MinerU job has no complete single-file result")
        output_id = _identifier(files[0].get("output_files", {}).get("zip", {}).get("file_id"))
        # Redirects remain disabled: OA bytes must never leave the local service.
        response = client.get(f"/v1/files/{output_id}/content")
        if 300 <= response.status_code < 400:
            raise MineruResponseError("MinerU output redirects are forbidden")
        return response


def parse_with_mineru(
    file_path: Path,
    settings: Settings,
    output_dir: Path | None = None,
    *,
    profile_version: str = "legacy",
    parse_method: str = "auto",
) -> ParseResult:
    from .mineru_runtime import runtime
    if not settings.mineru.enabled:
        raise RuntimeError("MinerU is not enabled in configuration")
    if not Path(file_path).is_file():
        raise FileNotFoundError(file_path)
    with runtime(settings):
        return _parse_with_running_mineru(file_path, settings, output_dir,
            profile_version=profile_version, parse_method=parse_method)


def _replace_directory_atomically(staging: Path, final_dir: Path) -> None:
    """Swap ``staging`` into ``final_dir`` while keeping a rollback backup."""
    backup: Path | None = None
    if final_dir.exists():
        backup = final_dir.with_name(f".{final_dir.name}.backup-{uuid4().hex[:8]}")
        final_dir.rename(backup)
    try:
        staging.rename(final_dir)
    except BaseException:
        if backup is not None and backup.exists() and not final_dir.exists():
            backup.rename(final_dir)
        raise
    if backup is not None and backup.exists():
        shutil.rmtree(backup, ignore_errors=True)


def _request_image_aware(file_path: Path, settings: Settings, staging: Path, parse_method: str):
    """Represent multi-picture JPEGs as separate pages for the local OCR service."""
    if file_path.suffix.casefold() in {".jpeg", ".jpg", ".mpo"}:
        import fitz
        from PIL import Image, ImageOps, UnidentifiedImageError

        try:
            image = Image.open(file_path)
        except UnidentifiedImageError:
            return _request_parse(file_path, settings, parse_method=parse_method)
        with image:
            if image.format == "MPO" and image.n_frames > 1:
                if image.n_frames > 32:
                    raise MineruResponseError("multi-picture frame limit exceeded")
                target = staging / "frames.pdf"
                with fitz.open() as pdf:
                    pixels = 0
                    for index in range(image.n_frames):
                        image.seek(index)
                        pixels += image.width * image.height
                        if pixels > 80_000_000:
                            raise MineruResponseError("multi-picture pixel limit exceeded")
                        frame = ImageOps.exif_transpose(image).convert("RGB")
                        scale = min(1.0, 1440 / max(frame.size))
                        page = pdf.new_page(width=frame.width * scale, height=frame.height * scale)
                        pixmap = fitz.Pixmap(fitz.csRGB, frame.width, frame.height, frame.tobytes(), False)
                        page.insert_image(page.rect, pixmap=pixmap)
                    pdf.save(target, deflate=True)
                try:
                    return _request_parse(target, settings, parse_method="ocr")
                finally:
                    target.unlink(missing_ok=True)
    return _request_parse(file_path, settings, parse_method=parse_method)


def _parse_with_running_mineru(file_path, settings, output_dir=None, *,
                              profile_version="legacy", parse_method="auto") -> ParseResult:
    if not settings.mineru.enabled:
        raise RuntimeError("MinerU is not enabled in configuration")
    file_path = Path(file_path)
    if not file_path.is_file():
        raise FileNotFoundError(file_path)

    # The local GPU service can briefly delay its health response while publishing
    # a previous result.  Do not turn that transient condition into a document
    # conversion failure.
    health = _health_payload(settings, attempts=3)
    target_root = output_dir or file_path.parent / ".parse"
    target_root.mkdir(parents=True, exist_ok=True)
    final_dir = target_root / "mineru-api-v1"
    staging = Path(tempfile.mkdtemp(prefix=".mineru-staging-", dir=target_root))

    try:
        response = _request_image_aware(file_path, settings, staging, parse_method)
        if response.status_code >= 400:
            raise MineruResponseError(
                f"MinerU HTTP {response.status_code}: {response.text[:300]}"
            )
        content_type = response.headers.get("content-type", "").lower()
        prefix = response.content.lstrip()[:32].lower()
        if "html" in content_type or prefix.startswith((b"<!doctype html", b"<html")):
            raise MineruResponseError("MinerU returned HTML instead of a parse archive")

        staged_markdown = _extract_mineru_zip(response.content, staging)
        relative_markdown = staged_markdown.relative_to(staging)
        _replace_directory_atomically(staging, final_dir)
        markdown_path = final_dir / relative_markdown
        text = markdown_path.read_text(encoding="utf-8")
        quality = assess_quality(text, file_path)
        version = str(
            health.get("version") or "api-v1"
        )
        return ParseResult(
            output_path=markdown_path,
            engine="mineru",
            engine_version=version,
            quality_score=quality["quality_score"],
            warnings=quality["warnings"],
            text_length=quality["text_length"],
            chinese_char_ratio=quality["chinese_char_ratio"],
            replacement_char_ratio=quality["replacement_char_ratio"],
            table_count=quality["table_count"],
            image_count=quality["image_count"],
            profile_version=profile_version,
        )
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
