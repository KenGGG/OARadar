from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
import hashlib
import html
import io
import json
import re
import unicodedata
from time import monotonic
from typing import Callable
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
import zipfile
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError, Page

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PageSnapshot:
    name: str
    source_url: str
    html: str = field(repr=False)


@dataclass(frozen=True)
class DirectAttachment:
    attachment_key: str
    filename: str
    file_url: str | None
    size_bytes: int | None
    mime_type: str | None = None
    file_role: str = "direct_attachment"
    content: bytes | None = field(default=None, repr=False)
    download_status: str = "discovered"


def attachment_display_filename(value: str) -> str:
    """Remove CAP4's display size badge, including legacy '(1M)' labels."""
    value = unicodedata.normalize('NFKC', html.unescape(value)).strip()
    return re.sub(r'\s*\(\s*\d+(?:\.\d+)?\s*(?:[KMGT](?:I?B)?|B)\s*\)\s*$', '', value, flags=re.I).strip()


def attachment_filename_identity(value: str) -> str:
    return ''.join(attachment_display_filename(value).split())


def same_attachment_filename(first: str, second: str) -> bool:
    first, second = attachment_filename_identity(first), attachment_filename_identity(second)
    if first == second:
        return True
    for shortened, full in ((first, second), (second, first)):
        if "..." in shortened:
            parts = shortened.split("...")
            if any(parts) and re.fullmatch(".+".join(re.escape(part) for part in parts), full):
                return True
    return False


def deduplicate_attachment_views(attachments) -> tuple[DirectAttachment, ...]:
    """Merge alternate UI representations, never distinct canonical file IDs.

    Identity is scoped to this container and requires both filename and bytes.
    CAP4 widget/batch keys identify UI entries, not independently proven files.
    """
    groups = {}
    for index, attachment in enumerate(attachments):
        if attachment.content is None:
            signature = ("unverified", index)
        else:
            signature = hashlib.sha256(attachment.content).digest()
        groups.setdefault(signature, []).append(attachment)
    result = []
    priority = {"official_body": 3, "official_attachment": 2, "direct_attachment": 1}
    for group in groups.values():
        canonical = [a for a in group if not a.attachment_key.startswith(("cap4-widget:", "cap4:"))]
        aliases = [a for a in group if a not in canonical]
        if not aliases or len(group) == 1:
            result.extend(group)
            continue
        if not canonical:
            # Two separate controls in the same UI may be separate OA files.
            strategies = {a.attachment_key.split(":", 1)[0] for a in aliases}
            if len(strategies) == 1:
                result.extend(group)
                continue
            canonical = [aliases[0]]
            aliases = aliases[1:]
        for alias in aliases:
            candidates = [i for i, a in enumerate(canonical) if same_attachment_filename(a.filename, alias.filename)]
            exact = [i for i in candidates if attachment_filename_identity(canonical[i].filename) == attachment_filename_identity(alias.filename)]
            if exact:
                candidates = exact
            if not candidates:
                canonical.append(alias)
            elif len(candidates) == 1:
                index = candidates[0]
                current = canonical[index]
                filename = attachment_display_filename(alias.filename) if "..." in unicodedata.normalize("NFKC", current.filename) and "..." not in unicodedata.normalize("NFKC", alias.filename) else attachment_display_filename(current.filename)
                canonical[index] = replace(current, filename=filename, file_role=max((current.file_role, alias.file_role), key=lambda role: priority.get(role, 0)))
            else:
                # A display alias that matches multiple genuine OA IDs cannot
                # safely be assigned by its bytes or a shortened label alone.
                canonical.append(alias)
        result.extend(canonical)
    return tuple(result)


@dataclass(frozen=True)
class RelatedContainerCapture:
    container_key: str
    parent_container_key: str
    page_family: str
    depth: int
    source_url: str
    snapshots: tuple[PageSnapshot, ...]
    attachments: tuple[DirectAttachment, ...]
    has_unvisited_children: bool = False
    attachment_inventory_confirmed_empty: bool = False


@dataclass(frozen=True)
class DetailCapture:
    detail_url: str
    page_family: str
    body: tuple[PageSnapshot, ...]
    workflow: tuple[PageSnapshot, ...]
    attachments: tuple[DirectAttachment, ...]
    related_containers: tuple[RelatedContainerCapture, ...] = ()
    capture_issues: tuple[dict[str, object], ...] = ()
    no_attachment_confirmed: bool = False


class AuthRequiredError(RuntimeError):
    """OA redirected the detail popup to the login page."""


class CollaborationDetailAdapter:
    _IGNORED_FRAME_MARKERS = (
        "downloadfile", "downloadiframe", "iframeright", "formrelative",
        "communicationbtns", "caozuo_more", "iframe_mask", "attachmentlist",
    )

    def __init__(
        self,
        list_page: Page,
        attachment_resolver: Callable[[str], tuple[bytes | None, str | None] | None] | None = None,
        inventory_only: bool = False,
    ):
        self.list_page = list_page
        self.attachment_resolver = attachment_resolver
        self.inventory_only = inventory_only
        self._capture_issues: list[dict[str, object]] = []
        self._last_download_failure: str | None = None
        self._last_attachment_inventory_confirmed_empty = False

    def _capture_timed_out(self, deadline: float | None, stage: str) -> bool:
        if deadline is None or monotonic() < deadline:
            return False
        issue = {"kind": "capture_timeout", "stage": stage}
        if issue not in self._capture_issues:
            self._capture_issues.append(issue)
        return True

    @staticmethod
    def _read_download_payload(path: Path | None) -> bytes | None:
        """Accept a non-empty binary browser download, never an OA HTML response."""
        if path is None:
            return None
        try:
            payload = path.read_bytes()
        except OSError:
            return None
        stripped = payload.lstrip().lower()
        if not payload or stripped.startswith((b"<!doctype", b"<html", b"<head", b"<body")):
            return None
        return payload

    @classmethod
    def _completed_download_payload(cls, download) -> bytes | None:
        """Read bytes only after Chromium reports a completed download."""
        if download.failure() is not None:
            return None
        return cls._read_download_payload(download.path())

    def _browser_download_payload(self, page: Page, trigger, timeout_ms: int) -> bytes | None:
        self._last_download_failure = None
        try:
            with page.expect_download(timeout=min(timeout_ms, 30_000)) as download_info:
                trigger()
            download = download_info.value
            # failure() and path() wait for completion without a timeout. Local
            # Chromium uses a .crdownload file until it renames the finished
            # file to the artifact path. Poll while pumping browser events,
            # then consult Playwright's completion result before reading bytes.
            artifact = getattr(getattr(download, '_impl_obj', None), '_artifact', None)
            artifact_path = getattr(artifact, 'absolute_path', None)
            if not artifact_path:
                download.cancel()
                self._last_download_failure = 'download completion path unavailable'
                return None
            path = Path(artifact_path)
            deadline = monotonic() + timeout_ms / 1000
            while not path.is_file() or Path(str(path) + '.crdownload').exists():
                if monotonic() >= deadline:
                    download.cancel()
                    self._last_download_failure = 'download completion timed out'
                    return None
                page.wait_for_timeout(100)
            self._last_download_failure = download.failure()
            payload = self._completed_download_payload(download)
            if payload is None and self._last_download_failure is None:
                self._last_download_failure = "download completed without a valid non-empty file"
            return payload
        except (PlaywrightError, TimeoutError, OSError) as exc:
            self._last_download_failure = f"{type(exc).__name__}: {exc}"
            return None

    @staticmethod
    def _cap4_filename(value: str) -> tuple[str, bool]:
        """Remove CAP4's display-only size suffix and identify plain 0-byte labels."""
        raw = value.strip()
        zero_byte_label = bool(re.search(r"\(\s*0\s*B\s*\)\s*$", raw, re.IGNORECASE))
        filename = attachment_display_filename(raw)
        return filename or raw, zero_byte_label

    @classmethod
    def _downloadable_cap4_names(cls, values: list[str]) -> list[str]:
        return [value for value in values if value.strip() and not cls._cap4_filename(value)[1]]

    @staticmethod
    def _response_content_type(response) -> str:
        return (response.headers.get("content-type") or "").lower() if response is not None else ""

    def capture_direct(self, base_url: str, workitem_id_text: str, max_depth: int = 10, total_timeout_seconds: int = 900, download_timeout_seconds: int = 60) -> DetailCapture:
        query = urlencode({"method": "summary", "openFrom": "listDone", "affairId": workitem_id_text, "showTab": "1"})
        detail_url = f"{base_url.rstrip('/')}/seeyon/collaboration/collaboration.do?{query}"
        return self.capture(
            workitem_id_text,
            max_depth=max_depth,
            total_timeout_seconds=total_timeout_seconds,
            download_timeout_seconds=download_timeout_seconds,
            direct_url=detail_url,
        )

    def capture(self, workitem_id_text: str, max_depth: int = 10, total_timeout_seconds: int = 900, download_timeout_seconds: int = 60, direct_url: str | None = None) -> DetailCapture:
        self._capture_issues = []
        if direct_url:
            detail = self.list_page.context.new_page()
            detail.goto(direct_url, wait_until="domcontentloaded")
        else:
            selector = f"input[name='workitemId'][value='{workitem_id_text}']"
            matches = [frame.locator(selector) for frame in self.list_page.frames
                       if frame.locator(selector).count() == 1]
            if len(matches) != 1:
                raise LookupError(f"workitem is not present on the current list page: {workitem_id_text}")
            checkbox = matches[0]
            before = set(self.list_page.context.pages)
            subject_cell = checkbox.locator("xpath=ancestor::tr").locator("td[abbr='subject']")
            subject_cell.click(force=True)
            detail = self._wait_new_page(before)
        capture_deadline = monotonic() + total_timeout_seconds
        try:
            detail.wait_for_load_state("domcontentloaded")
            self._wait_dynamic_content(detail, max_wait_ms=1500)
            path = urlsplit(detail.url).path
            if path.rstrip("/") in {"/cas/login", "/seeyon/main.do"}:
                raise AuthRequiredError(f"OA session redirected to {path}")
            body = self._snapshots(detail, "body")
            default_role = "official_attachment" if "/govdoc/govdoc.do" in path else "direct_attachment"
            attachments: tuple[DirectAttachment, ...] = ()
            root_inventory_confirmed_empty = False
            defer_root_inventory = path in {
                "/seeyon/collaboration/collaboration.do",
                "/seeyon/govdoc/govdoc.do",
            }
            if not defer_root_inventory:
                attachments = self._download_files(
                    detail, default_role, capture_deadline, download_timeout_seconds,
                )
                root_inventory_confirmed_empty = self._last_attachment_inventory_confirmed_empty
            if "/collaboration/collaboration.do" in path:
                family = "collaboration"
                root_key = f"collaboration:{workitem_id_text}"
                related = self._crawl_associated(detail, root_key, 1, max_depth, set(), capture_deadline, download_timeout_seconds)
                attachments = self._download_files(
                    detail, default_role, capture_deadline, download_timeout_seconds,
                )
                root_inventory_confirmed_empty = self._last_attachment_inventory_confirmed_empty
                workflow = self._optional_workflow(detail, 1500)
            elif "/mdf-node/meta/voucher/" in path:
                family = "expense_voucher"
                related = []
                flow = detail.get_by_text("流程", exact=True)
                if flow.count():
                    flow.first.click(force=True)
                    self._wait_dynamic_content(detail, max_wait_ms=1000)
                    workflow = self._workflow_snapshot(detail)
                else:
                    workflow = ()
            elif "/nccloud/thirdpartybyyfk" in path:
                family = "nccloud_finance"
                related = []
                workflow = ()
            elif "/govdoc/govdoc.do" in path:
                family = "govdoc"
                root_key = f"govdoc:{workitem_id_text}"
                related = self._crawl_associated(detail, root_key, 1, max_depth, set(), capture_deadline, download_timeout_seconds)
                attachments = self._download_files(
                    detail, default_role, capture_deadline, download_timeout_seconds,
                )
                root_inventory_confirmed_empty = self._last_attachment_inventory_confirmed_empty
                flow = detail.get_by_text("流程", exact=True)
                if flow.count():
                    flow.first.click(force=True)
                    self._wait_dynamic_content(detail, max_wait_ms=1000)
                    workflow = self._workflow_snapshot(detail)
                else:
                    workflow = ()
            elif "/seeyon/meeting.do" in path:
                # Meeting detail pages expose their body and direct attachments
                # but do not have the collaboration workflow/association controls.
                family = "meeting"
                related = []
                workflow = ()
            else:
                raise ValueError(f"unsupported detail page family: {path}")
            no_attachment_confirmed = self._can_confirm_no_attachment(
                root_confirmed_empty=root_inventory_confirmed_empty,
                related=tuple(related),
                capture_issues=tuple(self._capture_issues),
            )
            has_any_attachment = bool(attachments) or any(
                container.attachments for container in related
            )
            if family in {"collaboration", "govdoc", "meeting"} and not has_any_attachment and not no_attachment_confirmed:
                reason = "OA detail page is blank" if not body else "OA attachment inventory is unavailable"
                raise LookupError(reason)
            return DetailCapture(
                detail_url=detail.url,
                page_family=family,
                body=body,
                workflow=workflow,
                attachments=attachments,
                related_containers=tuple(related),
                capture_issues=tuple(self._capture_issues),
                no_attachment_confirmed=no_attachment_confirmed,
            )
        finally:
            detail.close()

    def _wait_new_page(self, before: set[Page]) -> Page:
        for _ in range(120):
            pages = [page for page in self.list_page.context.pages if page not in before]
            if pages:
                return pages[-1]
            self.list_page.wait_for_timeout(100)
        raise RuntimeError("detail page did not open")

    def _optional_workflow(self, detail: Page, wait_ms: int) -> tuple[PageSnapshot, ...]:
        flow = detail.get_by_text("流程", exact=True)
        if not flow.count():
            return ()
        flow.first.click(force=True)
        self._wait_dynamic_content(detail, max_wait_ms=wait_ms)
        return self._workflow_snapshot(detail)

    @classmethod
    def _snapshots(cls, page: Page, prefix: str) -> tuple[PageSnapshot, ...]:
        snapshots: list[PageSnapshot] = []
        for index, frame in enumerate(page.frames):
            frame_name = frame.name or f"frame-{index}"
            identity = f"{frame_name} {frame.url}".lower()
            if any(marker in identity for marker in cls._IGNORED_FRAME_MARKERS):
                continue
            try:
                html = frame.content()
            except Exception:
                logger.debug("collector detail: skipping item after error", exc_info=True)
                continue
            if not html.strip():
                continue
            snapshots.append(PageSnapshot(frame_name, frame.url, html))
        return cls._select_effective_snapshots(tuple(snapshots), prefix)

    @staticmethod
    def _select_effective_snapshots(
        snapshots: tuple[PageSnapshot, ...], prefix: str
    ) -> tuple[PageSnapshot, ...]:
        """Select one meaningful document and discard OA utility iframes."""
        candidates: list[tuple[int, PageSnapshot]] = []
        seen_hashes: set[str] = set()
        for snapshot in snapshots:
            identity = f"{snapshot.name} {snapshot.source_url}".lower()
            if any(marker in identity for marker in CollaborationDetailAdapter._IGNORED_FRAME_MARKERS):
                continue
            digest = hashlib.sha256(snapshot.html.encode("utf-8")).hexdigest()
            if digest in seen_hashes:
                continue
            seen_hashes.add(digest)
            # Do not let an empty, script-heavy content frame outrank readable body text.
            visible_html = re.sub(r"<(script|style)\b[^>]*>.*?</\1\s*>|<!--.*?-->",
                                  " ", snapshot.html, flags=re.I | re.S)
            text = re.sub(r"<[^>]+>", " ", visible_html)
            text = re.sub(r"\s+", " ", text).strip()
            if len(text) < 2:
                continue
            score = min(len(text), 50_000)
            name = snapshot.name.lower()
            url = snapshot.source_url.lower()
            if "/content/content.do" in url:
                score += 100_000
            if "zwiframe" in name or "myformiframe" in name:
                score += 60_000
            if name == "main":
                score += 10_000
            candidates.append((score, snapshot))
        if not candidates:
            return ()
        selected = max(candidates, key=lambda entry: entry[0])[1]
        filename = "body.html" if prefix == "body" else f"{prefix}-body.html"
        return (PageSnapshot(filename, selected.source_url, selected.html),)

    @classmethod
    def _workflow_snapshot(cls, page: Page) -> tuple[PageSnapshot, ...]:
        selected = cls._snapshots(page, "workflow-source")
        if not selected:
            return ()
        source = selected[0]
        text = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", source.html, flags=re.I | re.S)
        text = re.sub(r"<br\s*/?>|</(?:p|div|li|tr|td|th|section)>", "\n", text, flags=re.I)
        text = re.sub(r"<[^>]+>", " ", text)
        entries: list[dict[str, str]] = []
        seen: set[str] = set()
        for raw in text.splitlines():
            value = re.sub(r"\s+", " ", raw).strip()
            if len(value) < 2 or value in seen:
                continue
            seen.add(value)
            entries.append({"text": value})
            if len(entries) >= 500:
                break
        payload = json.dumps(
            {"schema_version": 1, "source_url": source.source_url, "entries": entries},
            ensure_ascii=False,
            indent=2,
        )
        return (PageSnapshot("workflow.json", source.source_url, payload),)

    def _crawl_associated(self, page: Page, parent_key: str, parent_depth: int, max_depth: int, visited: set[str], deadline: float, download_timeout_seconds: int) -> list[RelatedContainerCapture]:
        captures: list[RelatedContainerCapture] = []
        associations = self._associated_documents(page)
        for association in associations:
            if self._capture_timed_out(deadline, "associated_containers"):
                break
            key = association["key"]
            if key in visited:
                continue
            visited.add(key)
            before = set(page.context.pages)
            try:
                href = association.get("href")
                if href:
                    child = page.context.new_page()
                    child.goto(str(href), wait_until="domcontentloaded")
                else:
                    frame = page.frames[association["frame_index"]]
                    frame.locator(f"[id='attachmentDiv_{key}'] a[onclick*='openDetailURL']").first.click(force=True)
                    child = self._wait_context_page(page, before)
            except Exception as exc:
                self._capture_issues.append({
                    "kind": "associated_container_unavailable",
                    "container_key": str(key),
                    "parent_container_key": parent_key,
                    "depth": parent_depth + 1,
                    "error_code": type(exc).__name__,
                })
                continue
            try:
                child.wait_for_load_state("domcontentloaded")
                self._wait_dynamic_content(child, max_wait_ms=5000)
                family = "govdoc" if "/govdoc/" in child.url else "associated_document"
                container_key = f"{family}:{key}"
                snapshots = self._snapshots(child, f"container-{parent_depth + 1}")
                attachments = self._download_files(child, "official_attachment", deadline, download_timeout_seconds)
                inventory_confirmed_empty = self._last_attachment_inventory_confirmed_empty
                child_depth = parent_depth + 1
                has_unvisited = child_depth == max_depth and bool(self._associated_documents(child))
                captures.append(RelatedContainerCapture(
                    container_key=container_key, parent_container_key=parent_key,
                    page_family=family, depth=child_depth, source_url=child.url,
                    snapshots=snapshots, attachments=attachments, has_unvisited_children=has_unvisited,
                    attachment_inventory_confirmed_empty=inventory_confirmed_empty,
                ))
                if child_depth < max_depth:
                    captures.extend(self._crawl_associated(child, container_key, child_depth, max_depth, visited, deadline, download_timeout_seconds))
            finally:
                child.close()
        return captures

    @staticmethod
    def _wait_context_page(source: Page, before: set[Page]) -> Page:
        # Poll the actual popup condition. Some govdoc links initialize OA-side
        # JavaScript before opening, so retain a bounded 12-second ceiling.
        for _ in range(120):
            pages = [
                page for page in source.context.pages
                if page not in before and getattr(page, "url", "about:blank") != "about:blank"
            ]
            if pages:
                return pages[-1]
            source.wait_for_timeout(100)
        raise RuntimeError("associated document did not open")

    @staticmethod
    def _can_confirm_no_attachment(
        *, root_confirmed_empty: bool,
        related: tuple[RelatedContainerCapture, ...],
        capture_issues: tuple[dict[str, object], ...],
    ) -> bool:
        """Require complete empty evidence across the whole reachable tree."""
        if not root_confirmed_empty or capture_issues:
            return False
        return all(
            not container.attachments
            and container.attachment_inventory_confirmed_empty
            and not container.has_unvisited_children
            for container in related
        )

    @staticmethod
    def _is_recipient_collaboration_link(href: str, context_text: str) -> bool:
        parsed = urlsplit(href)
        if parsed.path.rstrip("/") != "/seeyon/collaboration/collaboration.do":
            return False
        query = parse_qs(parsed.query)
        if query.get("method", [""])[0].lower() != "summary":
            return False
        if query.get("openFrom", [""])[0].lower() != "glwd":
            return False
        if not query.get("affairId", [""])[0]:
            return False
        compact = re.sub(r"\s+", "", context_text)
        if re.search(r"协同意见|处理人意见|回复意见|意见区", compact):
            return False
        return bool(
            query.get("baseObjectId", [""])[0]
            or re.search(r"接收人|接收单位|主送|抄送|阅知|传阅文件|收文", compact)
        )

    @staticmethod
    def _associated_documents(page: Page) -> list[dict[str, object]]:
        result: list[dict[str, object]] = []
        seen: set[str] = set()
        for frame_index, frame in enumerate(page.frames):
            # Legacy collaboration pages render associated edocs without an
            # assdoc/attsdata wrapper. Follow their existing read-only links.
            try:
                keys = frame.locator("[id^='attachment2Area'] [id^='attachmentDiv_']").evaluate_all(
                    """nodes => nodes.filter(node => node.querySelector('a[onclick*="openDetailURL"]'))
                    .map(node => node.id.slice('attachmentDiv_'.length))"""
                )
                for key in keys:
                    if key and key not in seen:
                        anchor = frame.locator(f"[id='attachmentDiv_{key}'] a[onclick*='openDetailURL']").first
                        onclick = html.unescape(anchor.get_attribute("onclick") or "")
                        match = re.search(r"openDetailURL\(\s*['\"](/seeyon/[^'\"]+)['\"]", onclick)
                        association = {"key": key, "frame_index": frame_index}
                        if match:
                            association["href"] = urljoin(page.url, match.group(1))
                        result.append(association)
                        seen.add(key)
            except Exception:
                logger.debug("collector detail: failed to extract legacy associations", exc_info=True)
            try:
                count = frame.locator("[comptype='assdoc'][attsdata]").count()
            except Exception:
                logger.debug("collector detail: skipping item after error", exc_info=True)
                continue
            for index in range(count):
                try:
                    raw = frame.locator("[comptype='assdoc'][attsdata]").nth(index).get_attribute("attsdata") or "[]"
                except Exception:
                    continue
                try:
                    entries = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                for entry in entries:
                    if entry.get("type") != 2 and str(entry.get("mimeType", "")).lower() != "edoc":
                        continue
                    key = str(entry.get("fileUrl") or entry.get("description") or entry.get("id") or "")
                    link = frame.locator(f"[id='attachmentDiv_{key}'] a[onclick*='openDetailURL']")
                    if key and link.count() and key not in seen:
                        result.append({"key": key, "frame_index": frame_index})
                        seen.add(key)
            try:
                links = frame.locator("a[href*='/seeyon/collaboration/collaboration.do']").evaluate_all(
                    """nodes => nodes.map(node => {
                        let context = '';
                        for (let current = node, depth = 0; current && depth < 8; current = current.parentElement, depth++) {
                            context += ' ' + (current.innerText || current.textContent || '');
                            if (current.tagName === 'TR' || current.tagName === 'TABLE' || current.tagName === 'FORM') break;
                        }
                        return {href: node.href || node.getAttribute('href') || '', context: context.slice(0, 1200)};
                    })"""
                )
            except Exception:
                logger.debug("collector detail: failed to extract collaboration links", exc_info=True)
                links = []
            try:
                onclick_links = frame.locator("[onclick*='openFrom=glwd'], [onclick*='openfrom=glwd']").evaluate_all(
                    """nodes => nodes.map(node => ({
                        onclick: node.getAttribute('onclick') || '',
                        context: [node.innerText || node.textContent || '', node.getAttribute('title') || '', node.parentElement?.innerText || ''].join(' ').slice(0, 1200),
                    }))"""
                )
            except Exception:
                logger.debug("collector detail: failed to extract onclick links", exc_info=True)
                onclick_links = []
            for entry in onclick_links:
                match = re.search(r"(['\"])(/[^'\"]*?/collaboration/collaboration\.do\?[^'\"]+)\1", html.unescape(str(entry.get("onclick") or "")), re.IGNORECASE)
                if match:
                    links.append({"href": match.group(2), "context": entry.get("context") or ""})
            for entry in links:
                href = urljoin(frame.url or page.url, str(entry.get("href") or ""))
                if not CollaborationDetailAdapter._is_recipient_collaboration_link(href, str(entry.get("context") or "")):
                    continue
                key = "collaboration-link:" + hashlib.sha256(href.encode("utf-8")).hexdigest()[:20]
                if key not in seen:
                    result.append({"key": key, "frame_index": frame_index, "href": href})
                    seen.add(key)
        return result

    def _download_files(self, page: Page, default_role: str, deadline: float | None = None, download_timeout_seconds: int = 60) -> tuple[DirectAttachment, ...]:
        self._last_attachment_inventory_confirmed_empty = False
        files: list[DirectAttachment] = []
        seen: set[str] = set()
        for frame in page.frames:
            if self._capture_timed_out(deadline, "attachments"):
                break
            try:
                links = frame.locator("a[_temp*='fileDownload.do?method=download']")
                descriptors = links.evaluate_all(
                    """(nodes, fallback) => {
                        const labels = [...document.querySelectorAll('span[fieldval*="displayName"]')];
                        return nodes.map(a => {
                            let role = fallback;
                            let node = a;
                            for (let i=0; node && i<8; i++, node=node.parentElement) {
                                const field = node.querySelector?.('span[fieldval*="displayName"]')?.getAttribute('fieldval') || '';
                                if (field.includes('displayName:"正文"')) { role = 'official_body'; break; }
                                if (field.includes('displayName:"附件"')) { role = 'official_attachment'; break; }
                            }
                            if (role === fallback) {
                                const block = a.closest('[id^="attachmentDiv_"]');
                                const prior = block ? labels.filter(x => x.compareDocumentPosition(block) & Node.DOCUMENT_POSITION_FOLLOWING).pop() : null;
                                if ((prior?.getAttribute('fieldval') || '').includes('displayName:"正文"')) role = 'official_body';
                            }
                            return {file_url:a.getAttribute('_temp'), key:a.getAttribute('_id') || '', filename:a.getAttribute('title'), role};
                        });
                    }""",
                    default_role,
                )
            except Exception:
                logger.debug("collector detail: skipping item after error", exc_info=True)
                continue
            for descriptor in descriptors:
                if self._capture_timed_out(deadline, "attachments"):
                    break
                file_url = descriptor.get("file_url")
                key = descriptor.get("key") or ""
                if not file_url or not key or key in seen:
                    continue
                seen.add(key)
                filename = descriptor.get("filename") or f"attachment-{key}"
                role = descriptor.get("role") or default_role
                if self.inventory_only:
                    files.append(DirectAttachment(
                        attachment_key=key, filename=filename, file_url=file_url,
                        size_bytes=None, mime_type=None, file_role=role,
                        content=None, download_status="discovered",
                    ))
                    continue
                reused = self.attachment_resolver(key) if self.attachment_resolver is not None else None
                if reused is not None:
                    content, mime_type = reused
                    files.append(DirectAttachment(
                        attachment_key=key, filename=filename, file_url=file_url,
                        size_bytes=len(content) if content is not None else None,
                        mime_type=mime_type, file_role=role, content=content,
                        download_status="downloaded" if content is not None else "known_download_failed",
                    ))
                    continue
                absolute = urljoin(getattr(frame, 'url', None) or page.url, file_url)
                content = None
                content_type = ""
                candidates = frame.locator("a[_temp]")
                for candidate_index in range(candidates.count()):
                    candidate = candidates.nth(candidate_index)
                    if candidate.get_attribute("_temp") == file_url:
                        content = self._browser_download_payload(
                            page,
                            # Legacy onclick code may perform synchronous I/O.
                            # Return from evaluate before invoking it so the
                            # download event timeout can still take effect.
                            lambda: candidate.evaluate("node => { setTimeout(() => node.click(), 0); }"),
                            download_timeout_seconds * 1000,
                        )
                        break
                if content is None:
                    response = None
                    for _attempt in range(2):
                        try:
                            response = page.context.request.get(
                                absolute, timeout=download_timeout_seconds * 1000
                            )
                            break
                        except PlaywrightError as exc:
                            self._last_download_failure = f'{type(exc).__name__}: {exc}'
                            continue
                    try:
                        content = response.body() if response is not None and response.ok else None
                    except PlaywrightError:
                        content = None
                    content_type = self._response_content_type(response)
                    if response is not None and not response.ok:
                        self._last_download_failure = f'attachment API returned HTTP {response.status}'
                    if content is not None and (
                        "text/html" in content_type
                        or content.lstrip().lower().startswith((b"<!doctype", b"<html"))
                    ):
                        self._last_download_failure = 'attachment API returned HTML instead of attachment'
                        content = None
                    if content == b'':
                        self._last_download_failure = 'attachment API returned an empty body'
                if content is None and Path(filename).suffix.lower() in {".htm", ".html"}:
                    try:
                        content = frame.content().encode("utf-8")
                        content_type = "text/html"
                    except PlaywrightError:
                        pass
                if not content:
                    content = None
                if content is None:
                    self._capture_issues.append({
                        "kind": "attachment_download_failed", "attachment_key": key,
                        "error": self._last_download_failure or "browser and API download failed",
                    })
                files.append(DirectAttachment(
                    attachment_key=key, filename=filename, file_url=file_url,
                    size_bytes=len(content) if content is not None else None,
                    mime_type=content_type, file_role=role,
                    content=content, download_status="downloaded" if content is not None else "download_failed",
                ))
        if self._capture_timed_out(deadline, "attachments"):
            return deduplicate_attachment_views(files)
        cap4_files = self._download_cap4_widgets(page, default_role, seen, deadline, download_timeout_seconds)
        files.extend(cap4_files)
        if (
            not self.inventory_only
            and not any(file.download_status == "downloaded" for file in cap4_files)
            and not self._capture_timed_out(deadline, "attachments")
        ):
            files.extend(self._download_cap4_batches(page, default_role, seen, deadline, download_timeout_seconds))
        if not self._capture_timed_out(deadline, "attachments"):
            panel_files, confirmed_empty = self._download_attachment_panel(
                page, default_role, seen, deadline, download_timeout_seconds,
            )
            files.extend(panel_files)
            if not files and not confirmed_empty:
                confirmed_empty = self._meeting_inventory_confirmed_empty(page)
            self._last_attachment_inventory_confirmed_empty = confirmed_empty
        return deduplicate_attachment_views(files)

    @staticmethod
    def _meeting_inventory_confirmed_empty(page: Page) -> bool:
        """Recognize OA meeting pages whose canonical attachment rows are all hidden."""
        if urlsplit(page.url).path.rstrip("/") != "/seeyon/meeting.do":
            return False
        for frame in page.frames:
            try:
                confirmed = frame.evaluate("""() => {
                    const primaryRow = document.querySelector('#attachmentTRAtt');
                    const primaryArea = document.querySelector('#attachmentAreaAtt');
                    if (!primaryRow || !primaryArea) return false;
                    const visible = node => Boolean(
                        node.offsetWidth || node.offsetHeight || node.getClientRects().length
                    );
                    const inventoryRows = [
                        ...document.querySelectorAll('[id^="attachmentTR"], [id^="attachment2TR"]')
                    ];
                    return !visible(primaryRow)
                        && primaryArea.childElementCount === 0
                        && !(primaryArea.textContent || '').trim()
                        && inventoryRows.every(row => !visible(row));
                }""")
                if confirmed:
                    return True
            except PlaywrightError:
                continue
        return False

    @staticmethod
    def _find_attachment_descriptor(onclick: str) -> tuple[str, str, str, str] | None:
        """Parse OA's legacy findAttachment(key, date, name, ext, hash) call."""
        match = re.search(r"\bfindAttachment\s*\((.*?)\)", onclick, re.DOTALL)
        if not match:
            return None
        source = match.group(1)
        values: list[str] = []
        index = 0
        while index < len(source):
            while index < len(source) and (source[index].isspace() or source[index] == ","):
                index += 1
            if index >= len(source) or source[index] not in {"'", '"'}:
                return None
            quote = source[index]
            index += 1
            value: list[str] = []
            while index < len(source):
                char = source[index]
                if char == "\\" and index + 1 < len(source):
                    value.append(source[index + 1])
                    index += 2
                    continue
                if char == quote:
                    index += 1
                    break
                value.append(char)
                index += 1
            else:
                return None
            values.append("".join(value))
        if len(values) < 5:
            return None
        key = values[0].strip() or values[4].strip()
        create_date = values[1].strip()
        name = values[2].strip()
        extension = values[3].strip().lstrip(".")
        version = values[4].strip()
        if not key or not name:
            return None
        filename = name if not extension or name.lower().endswith(f".{extension.lower()}") else f"{name}.{extension}"
        return key, create_date, filename, version

    def _download_attachment_panel(
        self,
        page: Page,
        default_role: str,
        seen: set[str],
        deadline: float | None,
        download_timeout_seconds: int,
    ) -> tuple[list[DirectAttachment], bool]:
        """Open the legacy paperclip panel and consume its findAttachment links."""
        opener = None
        for frame in page.frames:
            try:
                candidate = frame.locator("[title='查看附件列表']")
                if candidate.count():
                    opener = candidate.first
                    break
            except PlaywrightError:
                continue
        if opener is None:
            return [], False
        try:
            opener.click(force=True)
        except PlaywrightError:
            return [], False

        links_by_frame: list[tuple[object, object]] = []
        confirmed_empty = False
        for _ in range(20):
            links_by_frame = []
            confirmed_empty = False
            for frame in page.frames:
                try:
                    links = frame.locator("a[onclick*='findAttachment(']")
                    if links.count():
                        links_by_frame.append((frame, links))
                    empty = frame.get_by_text("无附件显示", exact=True)
                    if empty.count() and empty.first.is_visible():
                        confirmed_empty = True
                except PlaywrightError:
                    continue
            if links_by_frame or confirmed_empty:
                break
            if self._capture_timed_out(deadline, "attachment_panel"):
                break
            page.wait_for_timeout(100)

        files: list[DirectAttachment] = []
        for _frame, links in links_by_frame:
            for index in range(links.count()):
                if self._capture_timed_out(deadline, "attachment_panel"):
                    return files, False
                link = links.nth(index)
                try:
                    descriptor = self._find_attachment_descriptor(link.get_attribute("onclick") or "")
                except PlaywrightError:
                    continue
                if descriptor is None:
                    continue
                key, create_date, filename, version = descriptor
                if key in seen:
                    continue
                seen.add(key)
                file_url = "/seeyon/fileDownload.do?" + urlencode({
                    "method": "download",
                    "v": version,
                    "fileId": key,
                    "createDate": create_date,
                    "filename": filename,
                })
                if self.inventory_only:
                    files.append(DirectAttachment(
                        attachment_key=key, filename=filename, file_url=file_url,
                        size_bytes=None, mime_type=None, file_role=default_role,
                        content=None, download_status="discovered",
                    ))
                    continue
                reused = self.attachment_resolver(key) if self.attachment_resolver is not None else None
                if reused is not None:
                    content, mime_type = reused
                else:
                    absolute = page.url.split("/seeyon/")[0] + file_url
                    response = None
                    for _attempt in range(2):
                        try:
                            response = page.context.request.get(
                                absolute, timeout=download_timeout_seconds * 1000,
                            )
                            if response.ok:
                                break
                        except PlaywrightError as exc:
                            self._last_download_failure = f"{type(exc).__name__}: {exc}"
                    try:
                        content = response.body() if response is not None and response.ok else None
                    except PlaywrightError as exc:
                        self._last_download_failure = f"{type(exc).__name__}: {exc}"
                        content = None
                    mime_type = self._response_content_type(response)
                    if content is not None and (
                        "text/html" in mime_type
                        or content.lstrip().lower().startswith((b"<!doctype", b"<html"))
                    ):
                        self._last_download_failure = "file download API returned HTML"
                        content = None
                    if not content:
                        # Some legacy OA links return HTTP 200 with an empty body
                        # from fileDownload.do, while their page control still
                        # starts a valid browser download.
                        payload = self._browser_download_payload(
                            page, lambda: link.click(force=True),
                            min(download_timeout_seconds * 1000, 30_000),
                        )
                        if payload is not None:
                            content = payload
                if not content:
                    content = None
                status = "downloaded" if content is not None else "download_failed"
                if content is None:
                    self._capture_issues.append({
                        "kind": "attachment_download_failed", "attachment_key": key,
                        "error": self._last_download_failure or "attachment panel download failed",
                    })
                files.append(DirectAttachment(
                    attachment_key=key, filename=filename, file_url=file_url,
                    size_bytes=len(content) if content is not None else None,
                    mime_type=mime_type, file_role=default_role, content=content,
                    download_status=status,
                ))
        return files, confirmed_empty and not files

    def _download_cap4_widgets(
        self,
        page: Page,
        default_role: str,
        seen: set[str],
        deadline: float | None,
        download_timeout_seconds: int,
    ) -> list[DirectAttachment]:
        """Download each visible CAP4 attachment through its authenticated control."""
        files: list[DirectAttachment] = []
        for frame in page.frames:
            if self._capture_timed_out(deadline, "attachments"):
                break
            try:
                widgets = frame.locator(".cap4-attach__att")
                count = widgets.count()
            except PlaywrightError:
                continue
            for index in range(count):
                if self._capture_timed_out(deadline, "attachments"):
                    break
                widget = widgets.nth(index)
                try:
                    descriptor = widget.evaluate("""node => ({
                        filename: node.querySelector('.cap4-attach__aright')?.textContent?.trim() || node.textContent?.trim() || '',
                        field: node.closest('.cap4-attach')?.querySelector('.cap4-attach__left')?.textContent || ''
                    })""")
                    filename, zero_byte_label = self._cap4_filename(
                        descriptor.get("filename") or f"cap4-attachment-{index + 1}"
                    )
                    if zero_byte_label:
                        continue
                    key = f"cap4-widget:{hashlib.sha256((frame.url + filename).encode('utf-8')).hexdigest()[:20]}"
                    if key in seen:
                        continue
                    seen.add(key)
                    role = "official_body" if "正文" in (descriptor.get("field") or "") else "official_attachment"
                    if self.inventory_only:
                        files.append(DirectAttachment(
                            attachment_key=key, filename=filename, file_url=None,
                            size_bytes=None, mime_type=None, file_role=role,
                            content=None, download_status="discovered",
                        ))
                        continue
                    widget.hover(timeout=1000)
                    control = widget.locator(".cap4-attach__download").first
                    payload = self._browser_download_payload(
                        page,
                        lambda: control.click(force=True),
                        download_timeout_seconds * 1000,
                    )
                    if payload is None and Path(filename).suffix.lower() in {".htm", ".html"}:
                        payload = frame.content().encode("utf-8")
                    files.append(DirectAttachment(
                        attachment_key=key,
                        filename=filename,
                        file_url=None,
                        size_bytes=len(payload) if payload is not None else None,
                        mime_type=None,
                        file_role=role,
                        content=payload,
                        download_status="downloaded" if payload is not None else "download_failed",
                    ))
                except PlaywrightError:
                    continue
        return files

    def _download_cap4_batches(
        self,
        page: Page,
        default_role: str,
        seen: set[str],
        deadline: float | None,
        download_timeout_seconds: int,
    ) -> list[DirectAttachment]:
        """Handle newer Cap4 forms whose attachment DOM exposes only batch ZIP links."""
        files: list[DirectAttachment] = []
        for frame in page.frames:
            if self._capture_timed_out(deadline, "attachments"):
                break
            try:
                descriptors = frame.locator("a.cap4-attach-downall[href*='batchDownload/']").evaluate_all(
                    """nodes => nodes.map(node => ({
                        href: node.href,
                        field: node.closest('.cap4-attach')?.querySelector('.cap4-attach__left')?.textContent || '',
                        names: [...(node.closest('.cap4-attach')?.querySelectorAll('.cap4-attach__att .cap4-attach__aright') || [])].map(item => item.textContent.trim())
                    }))"""
                )
                if not descriptors:
                    descriptors = frame.locator(".cap4-attach__att").evaluate_all(
                        """nodes => nodes.map(node => ({
                            href: node.closest('.cap4-attach')?.querySelector('a[href*="batchDownload/"]')?.href || '',
                            field: node.closest('.cap4-attach')?.querySelector('.cap4-attach__left')?.textContent || '',
                            names: [node.querySelector('.cap4-attach__aright')?.textContent || '']
                        })).filter(item => item.href)"""
                    )
            except Exception:
                logger.debug("collector detail: skipping item after error", exc_info=True)
                continue
            for descriptor in descriptors:
                if self._capture_timed_out(deadline, "attachments"):
                    break
                href = descriptor.get("href") or ""
                if not href:
                    continue
                batch_key = hashlib.sha256(href.encode("utf-8")).hexdigest()[:16]
                if batch_key in seen:
                    continue
                seen.add(batch_key)
                try:
                    response = page.context.request.get(href, timeout=download_timeout_seconds * 1000)
                    payload = response.body() if response.ok else None
                except PlaywrightError:
                    payload = None
                if not payload or not zipfile.is_zipfile(io.BytesIO(payload)):
                    # Some Cap4 deployments reject APIRequestContext downloads but allow
                    # the same authenticated request through the browser download flow.
                    try:
                        links = frame.locator("a.cap4-attach-downall[href*='batchDownload/']")
                        for index in range(links.count()):
                            candidate = links.nth(index)
                            candidate_href = candidate.evaluate("node => node.href")
                            if candidate_href == href:
                                payload = self._browser_download_payload(
                                    page,
                                    lambda: candidate.click(force=True),
                                    download_timeout_seconds * 1000,
                                )
                                break
                    except (PlaywrightError, TimeoutError, OSError):
                        payload = None
                if not payload:
                    names = self._downloadable_cap4_names(descriptor.get("names") or [])
                    role = "official_body" if "正文" in (descriptor.get("field") or "") else "official_attachment"
                    for index, raw_name in enumerate(names):
                        key = f"cap4:{batch_key}:failed:{index}"
                        if key in seen:
                            continue
                        seen.add(key)
                        files.append(DirectAttachment(
                            attachment_key=key, filename=raw_name.strip() or f"attachment-{batch_key}-{index + 1}",
                            file_url=href, size_bytes=None, mime_type=None, file_role=role,
                            content=None, download_status="download_failed",
                        ))
                    continue
                try:
                    archive = zipfile.ZipFile(io.BytesIO(payload))
                    names = [name for name in archive.namelist() if name and not name.endswith("/")]
                except zipfile.BadZipFile:
                    names = self._downloadable_cap4_names(descriptor.get("names") or [])
                    role = "official_body" if "正文" in (descriptor.get("field") or "") else "official_attachment"
                    for index, raw_name in enumerate(names):
                        filename = raw_name.strip() or f"attachment-{batch_key}-{index + 1}"
                        key = f"cap4:{batch_key}:failed:{index}"
                        if key in seen:
                            continue
                        seen.add(key)
                        files.append(DirectAttachment(
                            attachment_key=key, filename=filename, file_url=href,
                            size_bytes=None, mime_type=None, file_role=role,
                            content=None, download_status="download_failed",
                        ))
                    continue
                role = "official_body" if "正文" in (descriptor.get("field") or "") else "official_attachment"
                for name in names:
                    filename = Path(name).name or f"attachment-{batch_key}"
                    key = f"cap4:{batch_key}:{name}"
                    if key in seen:
                        continue
                    seen.add(key)
                    content = archive.read(name)
                    files.append(DirectAttachment(
                        attachment_key=key, filename=filename, file_url=href,
                        size_bytes=len(content), mime_type=None, file_role=role,
                        content=content, download_status="downloaded",
                    ))
        return files

    @staticmethod
    def _wait_dynamic_content(page: Page, max_wait_ms: int, min_wait_ms: int = 600) -> None:
        """Wait for legacy OA iframe/attachment DOM to settle without a fixed full delay."""
        elapsed = 0
        previous: tuple | None = None
        stable = 0
        while elapsed < max_wait_ms:
            page.wait_for_timeout(100)
            elapsed += 100
            signature: list[tuple[str, int, int, int, int, int, int]] = []
            for frame in page.frames:
                try:
                    attachment_count = frame.locator("a[_temp*='fileDownload.do?method=download']").count()
                    association_count = frame.locator("[comptype='assdoc'][attsdata]").count()
                    cap4_batch_count = frame.locator("a.cap4-attach-downall[href*='batchDownload/']").count()
                    cap4_file_count = frame.locator(".cap4-attach__att").count()
                    panel_opener_count = frame.locator("[title='查看附件列表']").count()
                    child_count = frame.evaluate("() => document.body?.childElementCount || 0")
                    signature.append((
                        frame.url, attachment_count, association_count,
                        cap4_batch_count, cap4_file_count, panel_opener_count,
                        int(child_count),
                    ))
                except Exception:
                    continue
            current = tuple(signature)
            stable = stable + 1 if current == previous else 0
            previous = current
            inventory_dom_ready = len(signature) > 1 or any(
                attachment_count
                or association_count
                or cap4_batch_count
                or cap4_file_count
                or panel_opener_count
                for (
                    _url, attachment_count, association_count,
                    cap4_batch_count, cap4_file_count, panel_opener_count,
                    _child_count,
                ) in signature
            )
            if elapsed >= min_wait_ms and stable >= 2 and inventory_dom_ready:
                return
