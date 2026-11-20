"""Collect visible body and attachment labels without fetching attachments."""
import hashlib
import re
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlsplit

from oa_knowledge.collector.detail import CollaborationDetailAdapter, AuthRequiredError


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = max(0, self.hidden - 1)
        if tag in {"p", "div", "tr", "br"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden and data.strip():
            self.parts.append(data.strip() + " ")


def html_text(html: str) -> str:
    parser = PlainText(); parser.feed(html)
    return "".join(parser.parts).strip()


def forwarded_edoc_caption(title: str) -> str:
    return re.sub(r'\s*[(（]由[^()（）\r\n]{1,60}原发[)）]\s*$', '', title).strip()


def district_exchange_fields(text: str, caption: str) -> tuple[str, str] | None:
    """Extract exact title and issuer fields from a readable exchange form."""
    compact = re.sub(r'\s+', ' ', text).strip()
    match = re.fullmatch(
        r'公文交换表 区公文信息 .{0,500}?文件标题 (.{2,160}?) 交换编号 \d+ 文号 .{0,60}?'
        r'来文单位 (.{2,80}?) 拟文单位 (.{2,30}?) 收文日期 .{0,200}?'
        r'文件内容 .{20,6500}', compact)
    if match and match[1] == caption:
        return match[2], match[3]
    return None


def forwarded_edoc_evidence(page, base_url: str, title: str) -> dict | None:
    """Read a unique exact-title related edoc using its literal view URL."""
    caption = forwarded_edoc_caption(title)
    if caption == title.strip() or not 2 <= len(caption) <= 160:
        return None
    origin = urlsplit(base_url)

    def same_origin(url):
        target = urlsplit(url)
        return (target.scheme, target.netloc) == (origin.scheme, origin.netloc)

    parent = urlsplit(page.url)
    if not same_origin(page.url) or not parent.path.endswith('/collaboration/collaboration.do'):
        return None
    context_path = parent.path.removesuffix('/collaboration/collaboration.do')
    targets = set()
    for frame in page.frames:
        if not same_origin(frame.url):
            continue
        handlers = frame.locator('a[onclick*="openDetailURL"]').evaluate_all(
            """(nodes, caption) => nodes.filter(node => (node.getAttribute('title') || '').trim() === caption)
            .map(node => node.getAttribute('onclick'))""", caption)
        for handler in handlers:
            literal = re.fullmatch(r"""\s*openDetailURL\(\s*(['"])([^'"\r\n]+)\1(?:\s*,[^\r\n]*)?\)\s*;?\s*""",
                                   handler or '')
            if not literal:
                return None
            target = urljoin(frame.url, literal[2])
            parsed = urlsplit(target)
            params = parse_qs(parsed.query)
            if (not same_origin(target) or parsed.path != context_path + '/edocController.do'
                    or params.get('method') != ['detailIFrame'] or params.get('openFrom') != ['glwd']):
                return None
            targets.add(target)
    if len(targets) != 1:
        return None
    target = targets.pop()
    original = page.context.new_page()
    try:
        original.goto(target, wait_until='domcontentloaded')
        CollaborationDetailAdapter._wait_dynamic_content(original, max_wait_ms=5000, min_wait_ms=1500)
        if not same_origin(original.url) or urlsplit(original.url).path != context_path + '/govdoc/govdoc.do':
            return None
        forms = set()
        for frame in original.frames:
            if same_origin(frame.url) and urlsplit(frame.url).path == context_path + '/content/content.do':
                text = html_text(frame.content())
                if len(text) <= 8192 and district_exchange_fields(text, caption):
                    forms.add(text)
        if len(forms) != 1:
            return None
        text = forms.pop()
        return {'kind': 'oa_linked_district_exchange_form', 'caption': caption, 'text': text,
                'text_sha256': hashlib.sha256(text.encode('utf8')).hexdigest(),
                'target_sha256': hashlib.sha256(target.encode('utf8')).hexdigest()}
    finally:
        original.close()


def visible_attachment_labels(page) -> list[dict]:
    """Read explicit form field roles; never click a download control."""
    labels = []
    for frame in page.frames:
        try:
            values = frame.evaluate("""() => {
              const role = value => {
                const text = (value || '').replace(/\\s/g, '');
                const main = text === '正文' || /displayName:["']正文["']/.test(text);
                const reference = text === '附件' || /displayName:["']附件["']/.test(text);
                return main === reference ? null : main ? 'official_body' : 'official_attachment';
              };
              const result = [];
              for (const a of document.querySelectorAll('a[_temp*="fileDownload.do?method=download"]')) {
                let found = null, ambiguous = false;
                for (let node = a.parentElement, depth = 0; node && depth < 8; node = node.parentElement, depth++) {
                  const roles = new Set([...node.querySelectorAll('span[fieldval]')].map(x => role(x.getAttribute('fieldval'))).filter(Boolean));
                  if (roles.size > 1) { ambiguous = true; break; }
                  if (roles.size === 1) { found = [...roles][0]; break; }
                }
                if (!found && !ambiguous) {
                  const block = a.closest('[id^="attachmentDiv_"]');
                  const prior = block && [...document.querySelectorAll('span[fieldval]')].filter(x => x.compareDocumentPosition(block) & Node.DOCUMENT_POSITION_FOLLOWING).pop();
                  found = prior ? role(prior.getAttribute('fieldval')) : null;
                }
                if (found) result.push({filename: a.getAttribute('title') || a.textContent || '', attachment_key: a.getAttribute('_id') || '', role: found});
              }
              for (const widget of document.querySelectorAll('.cap4-attach__att')) {
                const field = widget.closest('.cap4-attach')?.querySelector('.cap4-attach__left');
                const found = role(field?.textContent);
                if (found) result.push({filename: widget.querySelector('.cap4-attach__aright')?.textContent || widget.textContent || '', attachment_key: widget.getAttribute('fileId') || '', role: found});
              }
              return result;
            }""")
            for value in values:
                if not isinstance(value, dict) or value.get('role') not in {'official_body', 'official_attachment'}:
                    continue
                raw = value.get('filename')
                if not isinstance(raw, str) or not raw.strip() or len(raw) > 400:
                    continue
                name, zero_byte = CollaborationDetailAdapter._cap4_filename(raw)
                if zero_byte:
                    continue
                key = value.get('attachment_key')
                label = {'filename': name, 'attachment_key': str(key) if key is not None else '', 'role': value['role']}
                if label not in labels:
                    labels.append(label)
        except Exception:
            continue
    return labels


def preview_detail(context, url: str, base_url: str, *, forwarded_title: str | None = None) -> dict:
    origin = urlsplit(base_url)
    target = urlsplit(url)
    if (target.scheme, target.netloc) != (origin.scheme, origin.netloc):
        raise ValueError("review_origin_mismatch")
    page = context.new_page()
    try:
        page.goto(url, wait_until="domcontentloaded")
        CollaborationDetailAdapter._wait_dynamic_content(page, max_wait_ms=5000)
        if urlsplit(page.url).netloc != origin.netloc or urlsplit(page.url).path in {"/cas/login", "/seeyon/main.do", "/seeyon/index.jsp"} or page.locator("#login_username").count():
            raise AuthRequiredError("review_auth_required")
        snapshots = CollaborationDetailAdapter._snapshots(page, "body")
        body = "\n".join(html_text(snapshot.html) for snapshot in snapshots)
        names = []
        for frame in page.frames:
            try:
                values = frame.evaluate("""() => [...document.querySelectorAll(
                    '[onclick*="download"], [onclick*="Download"], [fileId], [fileid], .attachment a, .attachment_name'
                  )].map(el => (el.textContent || el.getAttribute('title') || '').trim()).filter(Boolean)""")
                names.extend(value for value in values if len(value) < 400)
            except Exception:
                continue
        evidence = {"body": body[:200000], "body_truncated": len(body) > 200000,
                "attachment_labels": visible_attachment_labels(page), "attachment_label_scope": "visible_form_fields",
                "attachment_names": list(dict.fromkeys(names)), "attachment_count": None,
                "inventory_scope": "visible_labels_only", "source": "oa_body_preview",
                "review_complete": False, "content_available": bool(body),
                "warning": "附件标签仅供预览，未遍历关联容器；数量仍为未知。未复核默认保留下载。"}
        if forwarded_title:
            linked = forwarded_edoc_evidence(page, base_url, forwarded_title)
            if linked:
                evidence['forwarded_edoc_evidence'] = linked
        return evidence
    finally:
        page.close()
