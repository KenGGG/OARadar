"""Real browser interactions using only synthetic HTTP responses.

Run after npm run build with OARADAR_BROWSER_TESTS=1. No OA connection is made.
"""
import functools
import json
import os
import socket
from pathlib import Path
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import sync_playwright, expect
from synthetic_browser import launch_chromium

from oa_knowledge.config import Settings, load_settings
from oa_knowledge.web.console_views import settings_view

pytestmark = pytest.mark.skipif(os.environ.get("OARADAR_BROWSER_TESTS") != "1", reason="Opt in to synthetic Chrome UI tests with OARADAR_BROWSER_TESTS=1")

@pytest.fixture
def live_console(tmp_path, request):
    """Serve the built console and actual API against an isolated SQLite archive."""
    import uvicorn
    from sqlalchemy.orm import Session

    from oa_knowledge.db.engine import create_db_engine
    from oa_knowledge.db.migrate import upgrade_database
    from oa_knowledge.web.knowledge_search import rebuild_search_index
    from oa_knowledge.web.app import create_web_app
    from test_workflow_console import seed_done
    from test_classification_private_config import _write_private_config

    settings = Settings.model_validate({"app": {"data_root": str(tmp_path / "data")}})
    settings.classification_private_dir = _write_private_config(tmp_path / "classification")
    engine = create_db_engine(settings.database_path)
    try:
        upgrade_database(settings.database_path)
        with Session(engine) as session:
            item_id = getattr(request, "param", None)
            item, manifest, source, export = seed_done(session, item_id=item_id, export_id=item_id + 2 if item_id else None)
            export.status = "success"
            item_id, manifest_id = item.id, manifest.id
            document = settings.workspace_root / export.markdown_relpath
            document.parent.mkdir(parents=True, exist_ok=True)
            document.write_text(
                "---\narchive_category_id: GROUP\ntags: [synthetic-tag]\n---\n"
                "# Synthetic integration preview\n\nIntegration body marker",
                encoding="utf-8",
            )
            from oa_knowledge.archive.integrity import sha256_file
            source.sha256 = export.source_sha256
            export.markdown_sha256 = sha256_file(document)
            session.commit()
        assert rebuild_search_index(settings, engine) == {"indexed": 1, "unavailable": 0}
    finally:
        engine.dispose()

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        settings.web.port = listener.getsockname()[1]
        url = f"http://127.0.0.1:{settings.web.port}/"
        app = create_web_app(settings)
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off"))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            with sync_playwright() as playwright:
                browser = launch_chromium(playwright)
                page = browser.new_page()
                page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(url) else route.abort())
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                try:
                    yield page, url, item_id, manifest_id
                finally:
                    browser.close()
                assert not errors
        finally:
            server.should_exit = True
            thread.join(timeout=5)


@pytest.fixture
def ui(config_file):
    assets = Path(__file__).parents[1] / "src/oa_knowledge/web/static"
    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(assets)))
    thread = Thread(target=server.serve_forever, daemon=True); thread.start()
    requests = []
    form = settings_view(load_settings(config_file))
    state = {"auth": True, "cleaned": False, "fail_action": False}
    summary = {"status": "working", "headline": "Synthetic workflow", "enabled": True, "total": 105, "eligible": 105, "complete": 1, "pending": 104, "failed": 0, "excluded": 0, "last_success_at": None, "last_scan_at": None, "next_run_at": None}
    def handle(route):
        url = urlsplit(route.request.url)
        if url.hostname != "127.0.0.1":
            route.abort(); return
        if not url.path.startswith("/api/"):
            route.continue_(); return
        path = url.path; method = route.request.method
        requests.append((method, path, parse_qs(url.query), route.request.post_data))
        status = 200
        if path == "/api/auth/status":
            data = {"required": not state["auth"], "authenticated": state["auth"]}
        elif path == "/api/auth/login":
            state["auth"] = True; data = {}
        elif path == "/api/settings":
            if method == "POST": status, data = 405, {"detail": "PATCH required"}
            elif method == "PATCH": data = {**form, "restart_required": True}
            else: data = form
        elif path == "/api/service-health": data = state.get("health", {"services": [], "classification": None})
        elif path == "/api/schedule/status": data = {"recent_runs": []}
        elif path == "/api/done-collection": data = {"inventory": state.get('inventory'), "download": None, "login": None, "review": None, "inventory_complete": True, "connection_configured": True, "suggestions": []}
        elif path == "/api/done-collection/start":
            state['inventory'] = {'id': 55, 'status': 'running', 'current': 1, 'total': 10, 'pause_requested': False, 'last_error': None, 'active_item': None, 'failed': 0}
            data = state['inventory']
        elif path == "/api/done-collection/55/pause":
            state['inventory']['status'] = 'paused'
            data = state['inventory']
        elif path == "/api/title-screening": data = {"plan": None}
        elif path == "/api/title-screening/settings": data = {"spec": None, "history": [], "plan_id": None}
        elif path == "/api/archive-classification/settings": data = {"spec": None, "history": []}
        elif path == "/api/overview/online-audit": data = {"run": None, "items": [], "item_pagination": {"pages": 1, "total": 0}}
        elif path == "/api/policies": data = []
        elif path == "/api/simple-status":
            data = {"generated_at": None, "overall_status": "attention", "archive": summary, "markdown": summary,
                    "integrity_check": state.get("integrity_check"),
                    "done": {}, "pending": {"status": "not_run", "headline": "等待首次扫描", "oa_pending_count": 1, "feishu_sent": 0, "feishu_failed": 0, "feishu_unknown": 1, "model_failed": 0, "model_fallback": 0},
                    "oa_activity": {"status": "unknown", "label": "合成测试", "detail": "未连接 OA", "heartbeat_at": None},
                    "attention": [{"label": "归档异常", "severity": "error", "jump": "done", "filter": "attention"}, {"label": "来源待复核", "severity": "warning", "jump": "markdown", "filter": "needs_review"}], "local_delivery": state.get('local_delivery', {"available": False})}
        elif path == "/api/done-archives":
            data = {"items": [], "total": 0, "metrics": {"oa_done_total": 0, "downloaded_items": 0, "verified_attachments": 0}}
        elif path == "/api/markdown-outputs":
            page = int(parse_qs(url.query).get("page", [1])[0])
            data = {"items": [{"id": page, "title": f"Synthetic page {page}", "source_type": "internal", "internal_category": "Synthetic", "markdown_count": 1, "delivery_status": "部分交付", "delivery": {"successful": 1, "expected": 2, "unsupported": 0, "failed": 1, "status": "partial"}}], "item_total": 105}
            if state.get("batch_retry"):
                data["items"] += [{**data["items"][0], "id": 11, "title": "Synthetic blocked"}]
        elif path == "/api/markdown-outputs/items/1/retry":
            data = {"enqueued": True}
        elif path == "/api/markdown-outputs/items/11/retry":
            status, data = 409, {"detail": "需要人工核对"}
        elif path == "/api/markdown-outputs/documents/17/content":
            data = {"text": "# Synthetic heading\n\nSynthetic paragraph\n\n- First\n- Second\n\n| Name | Value |\n| --- | --- |\n| Safe | 1 |\n\n<img src=x>", "truncated": False}
            if state.get("empty_preview"):
                data["text"] = " \n"
            if state.get("preview_error"):
                status, data = 503, {"detail": "合成预览暂不可读"}
        elif path == "/api/markdown-outputs/items/2/classification":
            state["classification_request"] = route.request.post_data_json
            data = {"status": "classified", "task_id": 91}
        elif path.startswith("/api/markdown-outputs/items/"):
            data = {"id": 2, "manifest_id": 42, "title": "Synthetic detail", "delivery_status": "部分交付", "delivery": {"status": "partial", "successful": 1, "expected": 2, "index_status": "success", "classification_status": "classified"}, "files": [], "documents": [{"id": 17, "name": "synthetic.md", "kind": "attachment", "relpath": "synthetic/synthetic.md", "status": "success", "engine": "synthetic", "error": None}], "tasks": [], "can_retry": True}
            if state.get("attachment_diagnostic"):
                data["files"] = [{"id": 8, "name": "synthetic.cad", "markdown_status": "暂不支持转换"}]
                data["recovery"] = {"stage": "附件转换", "reason": "存在不支持的附件格式", "next_step": "确认格式后再处理。"}
            if state.get("detail_error"):
                status, data = 503, {"detail": "合成详情暂不可读"}
        elif path == "/api/done-archives/42":
            data = {"id": 2, "manifest_id": 42, "title": "Synthetic archive", "archive_status": "downloaded", "files": [], "documents": [], "tasks": [], "delivery": None}
        elif path == "/api/pending-notifications":
            data = {"items": [{"id": 1, "title": "Synthetic pending", "summary_status": "current", "feishu_status": "unknown", "cleanup_status": "not_eligible"}], "total": 1}
        elif path == "/api/pending-notifications/1":
            data = {"id": 1, "delivery_id": 9, "title": "Synthetic pending", "feishu_status": state.get("delivery", "unknown"), "cleanup_status": "cleaned" if state["cleaned"] else "not_eligible", "occurrence_status": "cleaned" if state["cleaned"] else "active", "requires_delivery_reconciliation": "delivery" not in state, "can_retry_delivery": False, "can_retry_summary": False, "can_cleanup": False, "stages": {}, "ollama_summary": {"summary": "Synthetic retained body", "key_points": []}}
        elif path == "/api/pending-notifications/1/reconcile-delivery":
            state["delivery"] = route.request.post_data_json["outcome"]
            data = {"delivery_id": 9, "status": state["delivery"]}
        else:
            status, data = 404, {"detail": "Unexpected synthetic route"}
        route.fulfill(status=status, content_type="application/json", body=json.dumps(data, default=str), headers={"Set-Cookie": "oa_csrf=synthetic; Path=/; SameSite=Strict"})
    with sync_playwright() as playwright:
        browser = launch_chromium(playwright)
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", handle)
        try:
            yield page, f"http://127.0.0.1:{server.server_port}/", requests, state
        finally:
            browser.close()
            server.shutdown(); server.server_close(); thread.join(timeout=3)
        assert errors == []


@pytest.mark.parametrize('suspected',[False,True])
def test_task_monitor_shows_live_queue_and_distinguishes_suspected_stall(ui,suspected):
    page,url,_,state=ui
    state['local_delivery']={'available':True,'live':True,'source':'pipeline','status':'blocked' if suspected else 'running',
        'queued':66,'waiting_items':60,'running':1,'failed':0,'historical_failed':2,'member_checkpoints':20,
        'stall_suspected':suspected,'updated_at':'2026-10-31T14:00:00+00:00','last_progress_at':'2026-10-31T14:00:00+00:00'}
    page.goto(url+'#view=tasks')
    card=page.locator('article.batch-progress')
    expect(card).to_contain_text('待处理 66 条（60 个事项）')
    expect(card).to_contain_text('当前压缩包已处理 20 个子文件')
    expect(card).to_contain_text('历史失败记录 2 条')
    if suspected:expect(card).to_contain_text('长时间没有新的子文件检查点')
    else:expect(card).not_to_contain_text('当前队列已处理完')


def test_monitor_distinguishes_history_delivery_and_disk_evidence(ui):
    page, url, _, state = ui
    state["local_delivery"] = {
        "available": True, "live": True, "source": "pipeline", "worker_state": "running",
        "status": "finished", "failed": 3, "historical_failed": 6, "failed_complete": 2,
        "failed_incomplete": 1, "failed_excluded": 0, "failed_unverified": 0,
    }
    state["integrity_check"] = {
        "checked": 12, "missing": 1, "mismatch": 0, "unindexed": 2, "checked_at": "2026-10-31T14:00:00+00:00",
        "missing_assets": 1, "source_mismatch": 2, "unreadable": 3,
    }
    page.goto(url + "#view=tasks")
    card = page.locator("article.batch-progress")
    for text in ("当前队列空闲", "交付进程 · 运行中", "台账未交付 1 项", "台账已交付 2 项", "历史失败记录 6 条"):
        expect(card).to_contain_text(text)
    expect(page.get_by_text("核验 12 份", exact=False)).to_contain_text("缺失 1 份")
    expect(page.get_by_text("图片等资源缺失 1 份", exact=False)).to_contain_text("无法读取 3 份")


def test_health_identifies_waits_versions_and_retries(ui):
    page, url, _, state = ui
    state["health"] = {
        "server_code": {"loaded_code_sha256": "a" * 64}, "disk_code_sha256": "b" * 64, "schema_revision": "v2",
        "classification": {"revision": "v1", "last_batch": {}, "totals": {}, "retry_pending": 3, "review_required": 2},
        "services": [{"name": "每日已办同步", "owner": "daily_done", "state": "running", "status": "waiting",
                      "phase": "inventory", "run_date": "2026-10-31", "wait_reason": "writer_busy", "schema_revision": "v1"}],
    }
    page.goto(url + "#view=settings")
    page.get_by_text("后台服务与分类优化", exact=True).click()
    for text in ("与磁盘版本不一致", "与当前版本不一致", "待重试 3 项", "需人工复核 2 项", "等待数据库写入"):
        expect(page.get_by_text(text, exact=False).first).to_be_visible()


def test_restore_archive_settings_locks_editor_until_response(ui):
    page, url, _, _ = ui
    endpoint = "**/api/archive-classification/settings"
    spec = {"version": "synthetic", "classification": {"self_workflow_title_patterns": ["initial"]},
            "mappings": {"self_organization": {"id": "self", "name": "synthetic"},
                         "external_organizations": [], "group_organizations": [], "publication_series": []}}
    payload = {"spec": spec, "history": [], "plan_id": 1}
    page.route(endpoint, lambda route: route.fulfill(json=payload))
    page.goto(url + "#view=settings")
    page.get_by_text("本公司业务流程标题规则", exact=True).click()
    editor = page.get_by_label("本公司业务流程标题规则", exact=True)
    editor.fill("draft")
    pending = []
    page.route(endpoint, lambda route: pending.append(route))
    page.get_by_role("button", name="恢复当前分类设置").click()
    expect(editor).to_be_disabled()
    expect(editor).to_have_value("draft")
    pending.pop().fulfill(json=payload)
    expect(editor).to_be_enabled()
    expect(editor).to_have_value("initial")


def test_settings_save_uses_patch_and_warns_about_restart(ui):
    page, url, requests, _ = ui
    page.goto(url + "#view=settings")
    page.get_by_label("启用 Source Markdown 生成").uncheck()
    page.get_by_role("button", name="保存设置").first.click()
    expect(page.get_by_text("设置已保存").first).to_be_visible()
    saved = [entry for entry in requests if entry[:2] == ("PATCH", "/api/settings")]
    assert len(saved) == 1
    assert json.loads(saved[0][3])["markdown_export"]["enabled"] is False
    assert not any(entry[:2] == ("POST", "/api/settings") for entry in requests)


@pytest.mark.parametrize("view", ["overview", "done"])
def test_slow_initial_response_shows_loading_instead_of_empty_data(ui, view):
    page, url, _, _ = ui
    waiting = []
    endpoint = "simple-status" if view == "overview" else "done-archives"
    page.route(f"**/api/{endpoint}*", lambda route: waiting.append(route))
    page.goto(url + f"#view={view}")
    expect(page.get_by_role("status")).to_contain_text("正在读取")
    expect(page.get_by_text("没有符合条件的已办资料")).to_have_count(0)
    assert waiting
    waiting.pop().fallback()
    expect(page.locator(".core-flow" if view == "overview" else ".done-page")).to_be_visible()


def test_search_retry_merges_overlapping_ranked_pages(ui):
    page, url, _, _ = ui
    cursors = []
    def item(identifier, filename):
        return {"id": identifier, "item_id": 1, "title": "合成事项", "filename": filename,
                "category": None, "tags": [], "snippet": ""}
    def respond(route):
        cursors.append(route.request.post_data_json["before"])
        if len(cursors) == 2:
            route.fulfill(status=503, json={"detail": "合成错误"})
            return
        first = len(cursors) == 1
        route.fulfill(json={"items": [item(1, "first.txt")] if first else [item("1", "updated.txt"), item(2, "second.txt")],
                            "next_cursor": "r0:1" if first else None, "scanned": 3, "unavailable": 1})
    page.route("**/api/markdown-search", respond)
    page.goto(url + "#view=search")
    page.get_by_label("关键词", exact=True).fill("合成")
    page.get_by_role("button", name="检索", exact=True).click()
    page.get_by_role("button", name="继续检索").click()
    page.get_by_role("button", name="重试检索").click()
    results = page.get_by_role("list", name="检索结果")
    expect(results.get_by_role("listitem")).to_have_count(2)
    expect(results).to_contain_text("updated.txt")
    expect(results).to_contain_text("second.txt")
    expect(page.locator(".knowledge-status")).to_contain_text("2 / 3 份附件，已显示 2 条")
    assert cursors == [None, "r0:1", "r0:1"]


def test_markdown_paginates_resets_search_and_restores_url(ui):
    page, url, requests, _ = ui
    page.goto(url + "#view=markdown")
    page.get_by_role("button", name="下一页").click()
    expect(page.get_by_text("Synthetic page 2")).to_be_visible()
    page.reload()
    expect(page.get_by_text("Synthetic page 2")).to_be_visible()
    page.get_by_role("textbox", name="搜索 Markdown 事项").fill("search")
    expect(page.get_by_text("Synthetic page 1")).to_be_visible()
    assert "page=2" not in page.url
    assert any(q.get("query") == ["search"] and q.get("page") == ["1"] for _, path, q, _ in requests if path == "/api/markdown-outputs")


def test_attention_jump_applies_server_filter(ui):
    page, url, requests, _ = ui
    page.goto(url)
    page.get_by_role("button", name="归档异常 去处理").click()
    expect(page.get_by_role("heading", name="已办资料").first).to_be_visible()
    assert any(q.get("simple_status") == ["attention"] for _, path, q, _ in requests if path == "/api/done-archives")


def test_unknown_pending_cannot_resend_and_cleaned_body_is_hidden(ui):
    page, url, _, state = ui
    page.goto(url + "#view=pending&item=1")
    expect(page.get_by_text("飞书投递结果不确定", exact=False)).to_be_visible()
    expect(page.get_by_role("button", name="重试飞书投递")).to_have_count(0)
    state["cleaned"] = True
    page.reload()
    expect(page.get_by_text("本地待办内容已清理", exact=False)).to_be_visible()
    expect(page.get_by_text("Synthetic retained body")).to_have_count(0)


def test_markdown_detail_links_to_same_archive(ui):
    page, url, _, _ = ui
    page.goto(url + "#view=markdown&item=2")
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_text("部分交付", exact=True)).to_be_visible()
    expect(dialog.get_by_text("1 / 2", exact=True)).to_be_visible()
    dialog.get_by_role("button", name="查看原件归档").click()
    expect(page.get_by_role("dialog").get_by_text("Synthetic archive")).to_be_visible()
    assert "view=done" in page.url and "item=42" in page.url


def test_optional_local_auth_has_login_flow(ui):
    page, url, requests, state = ui
    state["auth"] = False
    page.goto(url)
    page.get_by_label("访问令牌").fill("synthetic-token")
    page.get_by_role("button", name="登录", exact=True).click()
    expect(page.get_by_role("heading", name="工作台", exact=True)).to_be_visible()
    assert any(method == "POST" and path == "/api/auth/login" for method, path, _, _ in requests)


def test_manual_delivery_reconciliation_requires_user_confirmation(ui):
    page, url, requests, _ = ui
    page.goto(url + "#view=pending&item=1")
    page.once("dialog", lambda dialog: dialog.dismiss())
    page.get_by_role("button", name="核对后登记已收到").click()
    assert not any(method == "POST" for method, _, _, _ in requests)
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="核对后登记已收到").click()
    expect(page.get_by_text("已记录核对结果", exact=False)).to_be_visible()
    posts = [(path, json.loads(body)) for method, path, _, body in requests if method == "POST"]
    assert posts == [("/api/pending-notifications/1/reconcile-delivery", {"delivery_id": 9, "outcome": "sent", "confirmed": True})]


def test_mobile_navigation_and_table_scroll_stay_within_viewport(ui):
    page, url, _, _ = ui
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(url + "#view=markdown")
    expect(page.get_by_text("Synthetic page 1")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.get_by_title("打开导航").click()
    page.get_by_role("navigation", name="一级导航").get_by_text("更多工具", exact=True).click()
    page.get_by_role("button", name="待办通知", exact=True).click()
    expect(page.get_by_text("Synthetic pending")).to_be_visible()

def test_markdown_preview_renders_document_safely_and_can_show_source(ui):
    page, url, _, _ = ui
    page.goto(url + "#view=markdown&item=2")
    dialog = page.get_by_role("dialog")
    dialog.get_by_role("button", name="预览 正文").click()
    expect(dialog.get_by_role("heading", name="Synthetic heading")).to_be_visible()
    expect(dialog.get_by_text("Synthetic paragraph")).to_be_visible()
    expect(dialog.get_by_role("listitem").filter(has_text="First")).to_be_visible()
    expect(dialog.get_by_role("cell", name="Safe")).to_be_visible()
    expect(dialog.locator("img")).to_have_count(0)
    dialog.get_by_role("button", name="查看源码").click()
    expect(dialog.locator("pre.markdown-preview")).to_contain_text("# Synthetic heading")


def test_task_history_ignores_late_refresh(live_console):
    page, url, *_ = live_console
    page.add_init_script("""(() => {
        const fetchOriginal = window.fetch.bind(window);
        window.historyReads = [];
        window.fetch = (input, init) => {
            if (!String(input).includes('/api/schedule/status?limit=50')) return fetchOriginal(input, init);
            return new Promise(resolve => window.historyReads.push(stage => resolve(
                new Response(JSON.stringify({recent_runs: [{run_key: stage, stage, status: 'completed'}]}),
                             {headers: {'Content-Type': 'application/json'}})
            )));
        };
    })()""")
    page.goto(url + "#view=tasks")
    button = page.get_by_role("button", name="刷新记录")
    button.click()
    button.click()
    assert page.evaluate("window.historyReads.length") >= 3
    page.evaluate("window.historyReads.at(-1)('scheduled_nightly')")
    row = page.get_by_role("row").filter(has_text="夜间同步")
    expect(row).to_be_visible()
    page.evaluate("window.historyReads.slice(0, -1).forEach(f => f('scheduled_hourly'))")
    page.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    expect(row).to_be_visible()
    expect(page.get_by_role("row").filter(has_text="定时扫描")).to_have_count(0)


@pytest.mark.parametrize("live_console", [None, (1 << 53) + 1], indirect=True)
def test_built_console_searches_real_archive_and_previews_local_markdown(live_console):
    page, url, item_id, manifest_id = live_console
    page.goto(url + "#view=search")
    page.get_by_label("关键词", exact=True).fill("Integration body marker")
    page.get_by_text("按来源或标签筛选", exact=True).click()
    page.get_by_label("搜索标签").fill("synthetic-tag")
    page.get_by_role("button", name="检索", exact=True).click()
    expect(page.get_by_text("Integration body marker", exact=True)).to_be_visible()
    page.get_by_role("button", name="查看事项").click()
    expect(page).to_have_url(f"{url}#view=markdown&item={item_id}")
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_role("heading", name="Synthetic report")).to_be_visible()
    dialog.get_by_role("button", name="预览 正文").click()
    expect(dialog.get_by_role("heading", name="Synthetic integration preview")).to_be_visible()
    expect(dialog.get_by_text("Integration body marker")).to_be_visible()
    dialog.get_by_role("button", name="查看原件归档").click()
    expect(page).to_have_url(f"{url}#view=done&item={manifest_id}")
    expect(page.get_by_role("dialog").get_by_text("synthetic.txt")).to_be_visible()
    page.get_by_role("dialog").get_by_role("button", name="返回解析与来源").click()
    expect(page).to_have_url(f"{url}#view=markdown&item={item_id}")
    page.get_by_role("dialog").get_by_role("button", name="返回知识检索").click()
    expect(page).to_have_url(url + "#view=search")
    expect(page.get_by_label("搜索标签")).to_have_value("synthetic-tag")
    expect(page.get_by_text("Integration body marker", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="查看事项")).to_be_focused()


@pytest.mark.parametrize(("kind", "label", "value"), [
    ("issuer_alias", "原件中的落款别名", "Synthetic Review Seal"),
    ("document_prefix", "年份前的文号代字", "合成发"),
])
@pytest.mark.parametrize("live_console", [None, (1 << 53) + 1], indirect=True)
def test_external_review_rule_persists_and_conflict_is_visible(live_console, tmp_path, kind, label, value):
    import re
    from oa_knowledge.classification.private_config import load_private_classification_config

    page, url, item_id, _ = live_console
    page.goto(f"{url}#view=markdown&item={item_id}")
    dialog = page.get_by_role("dialog")
    dialog.get_by_text("调整本条分类").click()
    dialog.get_by_label("文件性质").select_option("external")
    dialog.get_by_label("实际发文单位").fill("Synthetic Records Authority")
    expect(dialog.get_by_label("应用范围")).to_have_value("")
    dialog.get_by_label("应用范围").select_option(kind)
    dialog.get_by_label(label).fill(value)
    dialog.get_by_label("分类依据").fill("Verified synthetic signature")
    dialog.get_by_role("button", name="保存分类").click()
    expect(dialog.get_by_text("本条分类和本地规则均已保存。")).to_be_visible()
    config = load_private_classification_config(tmp_path / "classification")
    if kind == "issuer_alias":
        assert config.config.issuer_aliases[value] == "Synthetic Records Authority"
    else:
        assert any(rule.canonical_issuer == "Synthetic Records Authority" and re.fullmatch(rule.pattern, value + "〔2026〕8号")
                   for rule in config.config.document_number_issuers)
    dialog.get_by_label("实际发文单位").fill("Second Synthetic Authority")
    dialog.get_by_role("button", name="保存分类").click()
    expect(dialog.get_by_text("本条分类已保存。规则保存失败", exact=False)).to_be_visible()
    assert load_private_classification_config(tmp_path / "classification").config_sha256 == config.config_sha256


def test_partial_delivery_explains_the_affected_attachment_in_the_drawer(ui):
    page, base, _, state = ui
    state["attachment_diagnostic"] = True
    page.goto(f"{base}#view=markdown&filter=partial&item=2")
    drawer = page.get_by_role("dialog")
    expect(drawer.get_by_role("region", name="处理原因和下一步")).to_contain_text("存在不支持的附件格式")
    unfinished = drawer.get_by_role("region", name="尚未生成有效 Markdown 的附件")
    expect(unfinished).to_contain_text("synthetic.cad")
    expect(unfinished).to_contain_text("暂不支持转换")


def test_detail_and_preview_recover_from_read_errors_and_restore_focus(ui):
    page, url, _, state = ui
    state.update(detail_error=True, preview_error=True)
    page.goto(url + "#view=markdown&item=2")
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_role("alert")).to_contain_text("合成详情暂不可读")
    state["detail_error"] = False
    dialog.get_by_role("button", name="重试读取详情").click()
    preview = dialog.get_by_role("button", name="预览 正文")
    preview.click()
    expect(dialog.get_by_role("alert")).to_contain_text("合成预览暂不可读")
    state["preview_error"] = False
    dialog.get_by_role("button", name="重试预览").click()
    expect(dialog.get_by_role("heading", name="Synthetic heading")).to_be_visible()
    dialog.get_by_role("button", name="收起预览").click()
    expect(preview).to_be_focused()

    state["empty_preview"] = True
    preview.click()
    expect(dialog.get_by_role("status").filter(has_text="此 Markdown 文件没有正文。")).to_be_visible()

def test_markdown_category_filter_is_sent_to_server(ui):
    page, url, requests, _ = ui
    page.goto(url + "#view=markdown")
    with page.expect_request(lambda request: '/api/markdown-outputs?' in request.url and 'category=EXTERNAL' in request.url):
        page.get_by_text("更多筛选", exact=True).click()
        page.get_by_role("combobox", name="Markdown 状态或来源分类").select_option("category:EXTERNAL")
    expect(page.get_by_text("Synthetic page 1")).to_be_visible()
    assert any(q.get("category") == ["EXTERNAL"] for _, path, q, _ in requests if path == "/api/markdown-outputs")

def test_manual_classification_submits_only_this_item_without_oa_access(ui):
    page, url, requests, state = ui
    page.goto(url + "#view=markdown&item=2")
    dialog = page.get_by_role("dialog")
    dialog.get_by_text("调整本条分类").click()
    dialog.get_by_label("业务分类").select_option("04_财务资金与融资")
    dialog.get_by_label("分类依据").fill("人工核对合成材料后确认")
    dialog.get_by_role("button", name="保存分类").click()
    expect(dialog.get_by_text("分类已保存")).to_be_visible()
    assert state["classification_request"]["business_category"] == "04_财务资金与融资"
    assert state["classification_request"]["content_origin"] == "internal"
    assert any(path == "/api/markdown-outputs/items/2/classification" for _, path, _, _ in requests)
    assert not any(path.startswith("/api/done-archives/") and method == "POST" for method, path, _, _ in requests)

def test_model_advanced_parameters_are_collapsed_by_default(ui):
    page, url, _, _ = ui
    page.goto(url + "#view=settings")
    expect(page.get_by_text("最大输出")).not_to_be_visible()
    page.get_by_text("本地模型连接与参数", exact=True).click()
    page.get_by_text("高级参数").first.click()
    expect(page.get_by_text("最大输出")).to_be_visible()


def test_management_shortcut_and_clear_filter(ui):
    page, url, requests, _ = ui
    page.goto(url)
    expect(page.locator(".overview-action").first).to_contain_text("建议优先 · 归档异常")
    with page.expect_request(lambda request: '/api/markdown-outputs?' in request.url and 'status=needs_review' in request.url):
        page.get_by_role('button', name='来源待复核 去处理').click()
    expect(page.get_by_role('button', name='待复核', exact=True)).to_have_attribute('aria-pressed', 'true')
    page.get_by_role('button', name='清除筛选', exact=True).click()
    expect(page.get_by_role('button', name='全部', exact=True)).to_have_attribute('aria-pressed', 'true')
    assert any(query.get('status') == ['needs_review'] for _, path, query, _ in requests if path == '/api/markdown-outputs')
    page.get_by_role('button', name='返回工作台', exact=True).click()
    expect(page).to_have_url(url)


def test_idle_collection_is_collapsed_and_expands_on_request(ui):
    page, url, _, _ = ui
    page.goto(url + '#view=done')
    expect(page.get_by_role('button', name='同步清单', exact=True)).not_to_be_visible()
    page.get_by_role('navigation', name='一级导航').get_by_role('button', name='OA 采集').click()
    expect(page.get_by_role('button', name='同步清单', exact=True)).to_be_visible()


def test_task_monitor_reuses_workbench_status_during_navigation(ui):
    page, url, requests, _ = ui
    page.goto(url)
    expect(page.get_by_role("navigation", name="资料工作流")).to_be_visible()
    with page.expect_response(lambda response: "/api/schedule/status?" in response.url):
        page.get_by_role("button", name="查看任务监控", exact=False).click()
    expect(page.get_by_text("没有符合条件的运行记录。")).to_be_visible()
    assert sum(path == "/api/simple-status" for _, path, _, _ in requests) == 1


def test_mobile_menu_escape_restores_focus(ui):
    page, url, _, _ = ui
    page.set_viewport_size({'width': 390, 'height': 844})
    page.goto(url + '#view=markdown')
    menu = page.get_by_title('打开导航')
    menu.click()
    expect(menu).to_have_attribute('aria-expanded', 'true')
    page.keyboard.press('Escape')
    expect(menu).to_have_attribute('aria-expanded', 'false')
    expect(menu).to_be_focused()


def test_detail_keyboard_closes_and_restores_item_focus(ui):
    page, url, _, _ = ui
    page.goto(url + '#view=markdown')
    item = page.get_by_role('button', name='Synthetic page 1', exact=False)
    item.focus()
    page.keyboard.press('Enter')
    expect(page.get_by_role('dialog')).to_be_visible()
    page.keyboard.press('Escape')
    expect(page.get_by_role('dialog')).to_have_count(0)
    expect(item).to_be_focused()


def test_archive_detail_keyboard_restores_item_focus(live_console):
    page, url, _, _ = live_console
    page.goto(url + '#view=done')
    item = page.get_by_role('button', name='查看原件详情', exact=False)
    item.focus()
    page.keyboard.press('Space')
    expect(page.get_by_role('dialog')).to_be_visible()
    page.keyboard.press('Escape')
    expect(page.get_by_role('dialog')).to_have_count(0)
    expect(item).to_be_focused()


def test_collection_start_and_pause_are_explicit_actions(ui):
    page, url, requests, _ = ui
    page.goto(url + '#view=collection')
    page.get_by_role('button', name='同步清单', exact=True).click()
    expect(page.get_by_role('progressbar', name='清单同步进度')).to_have_attribute('value', '1')
    page.get_by_role('button', name='暂停', exact=True).click()
    expect(page.get_by_role('button', name='继续 / 重试', exact=True)).to_be_visible()
    posts = [(path, json.loads(body) if body else None) for method, path, _, body in requests if method == 'POST']
    assert posts == [('/api/done-collection/start', {'operation': 'done_inventory'}), ('/api/done-collection/55/pause', None)]


def test_batch_retry_keeps_blocked_rows_selected_and_reports_mixed_result(ui):
    page, url, requests, state = ui
    state["batch_retry"] = True
    page.goto(url + "#view=markdown")
    page.get_by_role("button", name="选择本页失败或部分交付").click()
    page.get_by_role("button", name="批量重试 (2)").click()
    feedback = page.get_by_role("status").filter(has_text="已提交")
    expect(feedback).to_contain_text("已提交 1 项，已有任务 0 项，提交失败 1 项")
    expect(feedback).to_contain_text("Synthetic blocked：需要人工核对")
    expect(page.get_by_role("checkbox", name="选择重试 Synthetic blocked")).to_be_checked()
    expect(page.get_by_role("checkbox", name="选择重试 Synthetic page 1")).not_to_be_checked()
    assert [path for method, path, _, _ in requests if method == "POST"] == [
        "/api/markdown-outputs/items/1/retry", "/api/markdown-outputs/items/11/retry",
    ]


def test_workbench_prioritizes_three_steps_and_collapses_secondary_tools(ui):
    page, url, _, _ = ui
    page.goto(f"{url}#view=overview")
    steps = page.get_by_role("navigation", name="资料工作流")
    expect(steps.get_by_role("button")).to_have_count(3)
    nav = page.get_by_role("navigation", name="一级导航")
    expect(nav.get_by_role("button", name="系统设置")).to_be_hidden()
    nav.get_by_text("更多工具", exact=True).click()
    expect(nav.get_by_role("button", name="系统设置")).to_be_visible()
    expect(page.get_by_text("归档、交付与通知统计", exact=True)).to_have_count(0)


def test_management_layout_at_desktop_and_mobile_sizes(ui, tmp_path):
    page, url, _, _ = ui
    destination = tmp_path
    views = {"overview": "工作台", "collection": "OA 采集", "tasks": "任务监控", "screening": "附件筛选",
             "pending": "待办通知", "done": "已办原件", "markdown": "解析与来源", "search": "知识检索", "settings": "系统设置"}
    for width, label in [(1440, 'desktop'), (390, 'mobile')]:
        page.set_viewport_size({'width': width, 'height': 1000 if width > 760 else 844})
        page.goto(url)
        for view, name in views.items():
            if width < 760:
                page.get_by_title("打开导航").click()
            navigation = page.get_by_role("navigation", name="一级导航")
            target = navigation.get_by_role("button", name=name, exact=True)
            if view in {"tasks", "screening", "done", "pending", "settings"} and not target.is_visible():
                navigation.get_by_text("更多工具", exact=True).click()
            target.click()
            expect(page).to_have_url(url + '#view=' + view)
            expect(page.get_by_role("heading", level=1, name=name)).to_be_visible()
            expect(page.locator('main.workspace section:visible, main.workspace details:visible').first).to_be_visible()
            assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth'), (view, label)
            page.screenshot(path=str(destination / f'{view}-{label}.png'), full_page=True)
