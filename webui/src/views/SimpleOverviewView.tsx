import { api } from "../lib/api"
import { Bell, BookOpen, CircleAlert, FileText, Server } from "lucide-react"
import { OverviewAuditPanel } from "./OverviewAuditPanel"
import type { BusinessTone, SimpleAttentionItem, SimpleStatusResponse } from "../types/simple-status"
import { time } from "../components/shared"

type Target = "overview" | "collection" | "tasks" | "screening" | "pending" | "done" | "markdown" | "search" | "settings"
const STATE: Record<BusinessTone, string> = { normal: "正常", completed: "当前任务已完成", attention: "需要处理", working: "处理中", fallback_used: "使用规则摘要", unknown: "状态未知", disabled: "未启用", not_run: "尚未运行" }
const tone = (status: BusinessTone) => status === "attention" ? "bad" : ["normal", "completed"].includes(status) ? "good" : ["working", "fallback_used"].includes(status) ? "warn" : "neutral"
type TaskAction = {
  label: string
  detail: string
  target: Target
  filter?: string
  priority: number
  kind: string
  severity: "error" | "warning"
}

function attentionAction(item: SimpleAttentionItem): TaskAction {
  const action = { label: item.label, target: item.jump, filter: item.filter, severity: item.severity }
  if (item.filter === "needs_review") return { ...action, priority: 1, kind: "人工复核", detail: item.detail || "查看需要人工核对的来源或原件证据。" }
  if (item.filter === "feishu_unknown") return { ...action, priority: 1, kind: "人工核对", detail: "核对实际投递结果，再登记已收到或未收到。" }
  if (item.filter === "partial") return { ...action, priority: 2, kind: "部分完成", detail: item.detail || "查看哪些附件暂不支持转换，哪些仍缺少有效输出。" }
  if (item.filter === "summary_failed") return { ...action, priority: 0, kind: "处理失败", detail: "打开摘要失败列表，检查原因并重试可恢复事项。" }
  if (item.jump === "pending") return { ...action, priority: 0, kind: "处理失败", detail: "查看投递错误，确认原因后处理失败通知。" }
  if (item.jump === "markdown") return { ...action, priority: 0, kind: "处理失败", detail: "查看交付失败的步骤，确认原件完整后重试。" }
  if (item.jump === "settings") return { ...action, priority: 0, kind: "配置异常", detail: "检查当前配置与服务状态。" }
  return { ...action, priority: 0, kind: "归档异常", detail: "查看原件归档异常，按事项核对缺件和下载状态。" }
}

function suggestedStep(data: SimpleStatusResponse): { target: Target; label: string; detail: string; filter?: string } {
  if (data.oa_activity.status === "working" || data.archive.status === "working" || data.markdown.status === "working" || data.local_delivery?.status === "running")
    return { target: "tasks", label: "查看运行进度", detail: "采集或交付任务正在处理，可查看最近进展。" }
  if (data.archive.pending > 0)
    return { target: "done", filter: "waiting_download", label: "查看待下载原件", detail: "已办清单中还有待下载原件，可先核对待下载事项。" }
  if (data.markdown.pending > 0)
    return { target: "markdown", filter: "pending", label: "查看待交付事项", detail: "查看原件进入本地解析与交付后的处理状态。" }
  if (data.markdown.complete > 0)
    return { target: "search", label: "检索已交付资料", detail: "可按附件正文、来源或标签查找资料。" }
  return { target: "collection", label: "检查采集状态", detail: "查看 OA 会话、清单同步和原件下载情况。" }
}

export function SimpleOverviewView({ data, onJump, monitor = false }: { data: SimpleStatusResponse; monitor?: boolean; onJump: (view: Target, filter?: string, item?: number | null) => void }) {
  const pending = data.pending
  const archive = data.archive
  const markdown = data.markdown
  const batch = data.local_delivery
  const total = batch?.scope_done_items || 0
  const processed = batch?.processed || 0
  const converted = markdown.successful_files || 0
  const expected = markdown.expected_files || 0
  const conversionState = { maintenance: "维护中，暂停接收任务", migration_required: "数据库版本待升级", paused: "任务已暂停", running: "正在转换", waiting: "等待处理", stopped: "转换任务已停止", blocked: "转换任务需要检查", finished: "当前队列空闲", unknown: "任务运行状态待核实" }
  const workerState = { running: "运行中", stopped: "已退出", heartbeat_only: "心跳正常，进程状态待核实", stale: "心跳过期", unknown: "状态待核实" }
  const check = data.integrity_check
  const checkIssues = check && (check.missing || check.mismatch || check.unindexed || check.missing_assets || check.source_mismatch || check.unreadable)
  const cards = [
    { title: "待办通知", icon: Bell, status: pending.status, headline: pending.headline, target: "pending" as Target,
      metrics: [["当前待办", pending.oa_pending_count], ["投递待核对", pending.feishu_unknown], ["投递失败", pending.feishu_failed], ["飞书成功", pending.feishu_sent], ["摘要失败", pending.model_failed], ["规则摘要", pending.model_fallback]],
      last: pending.last_feishu_success_at, next: pending.next_scan_at, scan: pending.last_scan_at },
    { title: "已办原件归档", icon: BookOpen, status: archive.status, headline: archive.headline, target: "done" as Target,
      metrics: [["已发现", archive.total], ["原件完整", archive.complete], ["待下载", archive.pending], ["归档异常", archive.failed], ["已排除", archive.excluded]],
      last: archive.last_success_at, next: archive.next_run_at, scan: archive.last_scan_at },
    { title: "Markdown 交付", icon: FileText, status: markdown.status, headline: markdown.headline, target: "markdown" as Target,
      metrics: [["完整交付", markdown.complete], ["交付失败", markdown.failed], ["待复核", markdown.review], ["待处理", markdown.pending], ["部分交付", markdown.partial], ["已排除", markdown.excluded]],
      last: markdown.last_success_at, next: markdown.next_run_at, scan: markdown.last_scan_at },
  ]
  const actions = data.attention.map(attentionAction)
  if (data.oa_activity.status === "disconnected" && /失效|过期|失败|认证/.test(data.oa_activity.detail)) {
    actions.unshift({ label: "检查 OA 登录", detail: "在本机浏览器确认登录，再继续原有采集任务。", target: "collection", priority: 0, kind: "采集阻塞", severity: "error" })
  }
  if (checkIssues) {
    actions.push({ target: "tasks", kind: "文件核验", label: "检查本地 Markdown 文件", severity: "error", priority: 0,
      detail: "上次文件核验发现异常，请查看核验时间与问题类型。" })
  }
  actions.sort((left, right) => left.priority - right.priority)
  const next = suggestedStep(data)
  const checkCount = (markdown.review ?? 0) + (markdown.partial ?? 0) + markdown.failed
  return <section className={`simple-overview ${monitor ? "" : "core-workbench"}`}>
    {!monitor && <>
    <nav className="core-flow" aria-label="资料工作流">
      <button type="button" onClick={() => onJump("collection")}><span>01</span><strong>采集原件</strong><small>{archive.pending > 0 ? `${archive.pending.toLocaleString()} 项待下载` : "同步清单并下载附件"}</small></button>
      <button type="button" onClick={() => onJump("markdown")}><span>02</span><strong>处理文档</strong><small>{checkCount > 0 ? `${checkCount.toLocaleString()} 项待检查` : "核对来源和转换结果"}</small></button>
      <button type="button" onClick={() => onJump("search")}><span>03</span><strong>查找资料</strong><small>搜索本地附件正文</small></button>
    </nav>
    <article className="simple-card overview-actions">
      <header><CircleAlert size={19}/><strong>需要你处理</strong><span className="overview-section-caption">处理阻塞，再复核和补齐结果</span></header>
      <div className="simple-card-body">
        {actions.length ? <div className="workbench-action-list">{actions.map((item, index) =>
          <button type="button" key={`${item.target}-${item.filter}-${item.label}`} className={`overview-action workbench-action ${item.severity}`} aria-label={`${item.label} 去处理`} onClick={() => onJump(item.target, item.filter)}>
            <span>{index === 0 ? `建议优先 · ${item.kind}` : item.kind}</span>
            <div><strong>{item.label}</strong><span>{item.detail}</span></div><b>进入处理 →</b>
          </button>
        )}</div> : <div className="overview-empty"><p>{next.detail}</p><button type="button" className="simple-link" onClick={() => onJump(next.target, next.filter)}>{next.label} →</button></div>}
      </div>
    </article>
    <div className="workbench-footer">
      <small>更新于 {time(data.generated_at)}</small>
      <button type="button" className="simple-link" onClick={() => onJump("tasks")}>查看任务监控 →</button>
    </div>
    </>}
    {monitor && <>
    <details className="simple-card workbench-metrics">
      <summary>归档、交付与通知统计</summary>
    <div className="simple-card-grid workflow-grid">{cards.map(card => <article className={`simple-card simple-card-${tone(card.status)}`} key={card.title}>
      <header><card.icon size={18}/><strong>{card.title}</strong><span className={`status status-${tone(card.status)}`}>{STATE[card.status]}</span></header>
      <div className="simple-card-body"><p className="simple-headline">{card.headline}</p><div className="simple-metrics">{card.metrics.slice(0, 3).map(([label,value]) => <div className="simple-metric" key={label}><span>{label}</span><strong>{typeof value === "number" ? value.toLocaleString() : "—"}</strong></div>)}</div><details className="workflow-secondary"><summary>运行时间与更多统计</summary><p className="simple-detail">最近成功：{time(card.last)}</p><p className="simple-detail">最近扫描：{time(card.scan)}</p><p className="simple-detail">{card.target === "markdown" ? "本地队列持续处理已验证原件" : `下次扫描：${time(card.next)}`}</p>{card.metrics.slice(3).map(([label,value]) => <p className="simple-detail" key={label}>{label}：{typeof value === "number" ? value.toLocaleString() : "—"}</p>)}</details><button type="button" className="simple-link" onClick={() => onJump(card.target)}>查看{card.title} →</button></div>
    </article>)}</div>
    </details>
    {batch?.live && <article className="simple-card batch-progress"><header><FileText size={18}/><strong>附件 Markdown 转换进度</strong><span>{batch.available ? conversionState[batch.status || "unknown"] : "状态暂不可读"}</span></header><div className="simple-card-body">
      <p>已成功转换 {converted.toLocaleString()} / {expected.toLocaleString()} 份附件{expected > 0 ? `（${(converted / expected * 100).toFixed(1)}%）` : ""} · 尚未成功 {Math.max(0, expected - converted).toLocaleString()} 份</p>
      {!!markdown.failed_files && <p className="bad-text">其中转换失败 {markdown.failed_files} 份，包含来源仍待复核的事项。</p>}
      <progress aria-label="附件转换成功进度" value={converted} max={expected || 1}/>
      {batch.source === "pipeline" && <>
        {batch.worker_state && <p>交付进程 · {workerState[batch.worker_state]}</p>}
        <p>正在执行 {batch.running || 0} 条 · 待处理 {batch.queued || 0} 条（{batch.waiting_items || 0} 个事项） · 已暂停 {batch.paused || 0} 项</p>
        {!!batch.failed && <p>最近一次任务失败 {batch.failed} 项{batch.failed_incomplete != null && <> · 台账未交付 {batch.failed_incomplete} 项 · 台账已交付 {batch.failed_complete} 项 · 已排除 {batch.failed_excluded} 项 · 交付待核对 {batch.failed_unverified} 项</>}</p>}
        {!!batch.member_checkpoints && <p>当前压缩包已处理 {batch.member_checkpoints} 个子文件 · 最近进展：{time(batch.last_progress_at || null)}</p>}
        {!!batch.historical_failed && <small>历史失败记录 {batch.historical_failed} 条，含后续已修复的任务。</small>}
        {batch.stall_suspected && <p className="bad-text">长时间没有新的子文件检查点，请检查解析服务；现有成果已保留。</p>}</>}
      {batch.stage === "preparing_markdown_delivery" ? <p>正在核对存量和分类结果：{processed} / {total} 项</p> : batch.current_title ? <p>当前事项：{batch.current_title}</p> : null}
      {batch.current_attachment && <p>当前附件：{batch.current_attachment}{batch.actual_format ? ` · ${batch.actual_format.toUpperCase()}` : ""}</p>}
      {batch.status === "stopped" || batch.status === "blocked" ? <p className="bad-text">任务未在正常运行，已转换成果保留。</p> : null}
      {batch.stale && batch.source === "pipeline" ? <p className="bad-text">转换服务心跳未及时更新，运行状态待核实。</p> : batch.stale && batch.status === "running" && <p>当前步骤耗时较长，转换进程仍在运行。</p>}
      {!batch.available && <p>{batch.message}</p>}
      <small>任务更新于 {time(batch.updated_at || null)} · 成功份数依据附件交付台账，磁盘文件状态以核验结果为准。</small>
    </div></article>}
    <article className="simple-card"><header><FileText size={18}/><strong>本地 Markdown 文件核验</strong></header>
      <div className="simple-card-body">{check ? <>
        <p className={checkIssues ? "bad-text" : ""}>核验 {check.checked.toLocaleString()} 份 · 缺失 {check.missing} 份 · 内容不一致 {check.mismatch} 份 · 未索引 {check.unindexed} 份</p>
        {check.missing_assets != null && <p>图片等资源缺失 {check.missing_assets} 份 · 原件校验异常 {check.source_mismatch} 份 · 无法读取 {check.unreadable} 份</p>}
        <small>核验于 {time(check.checked_at)}，仅反映当时检查的文件。</small>
      </> : <p>暂无文件核验记录，交付台账无法确认磁盘文件是否完整。</p>}</div>
    </article>
    <OverviewAuditPanel onOpen={id => onJump("done", "", id)}/>
    {archive.daily_sync?.enabled && <article className="simple-card"><header><BookOpen size={18}/><strong>每日已办自动更新</strong><span>{archive.daily_sync.active ? "后台已启用" : "后台未运行"}</span></header><div className="simple-card-body"><p>自动同步完整已办清单，按筛选规则下载新增附件，再进入 Markdown 转换和来源分类。</p><p>下次同步：{time(archive.daily_sync.next_run_at || null)} · 最近完整同步：{time(archive.daily_sync.last_scan_at || null)}</p><p>本轮已有 {archive.daily_sync.local_tasks_enqueued || 0} 项进入转换分类队列，成功交付进度以附件 Markdown 记录为准。</p>{archive.daily_sync.last_error && <p className="bad-text">{archive.daily_sync.last_error}</p>}</div></article>}
    <details className="simple-card overview-issue-details"><summary><Server size={15}/> 浏览器会话与后台信息</summary><div className="simple-card-body"><p>{data.oa_activity.status === "disconnected" ? "交互浏览器当前未连接" : data.oa_activity.label}</p><p>{data.oa_activity.status === "disconnected" ? "在线核验、定时同步由各自任务执行，请以对应进度为准。需要手动检查登录时，可前往 OA 采集打开浏览器。" : data.oa_activity.detail}</p><small>最后心跳：{time(data.oa_activity.heartbeat_at)}</small>{data.oa_activity.status === "working" && <p>{data.oa_activity.progress_total ? `已处理 ${data.oa_activity.progress_current || 0} / ${data.oa_activity.progress_total} 项` : "正在扫描更多页面"}</p>}</div></details>
    {!batch?.live && <details className="simple-card batch-progress"><summary>本地存量批量交付进度</summary><div className="simple-card-body">{batch?.available ? <><p>已处理 {processed} / {total} 项</p><progress aria-label="存量事项处理进度" value={processed} max={total || 1}/><p>完整交付 {(batch.complete_new_or_updated || 0) + (batch.complete_reused || 0)} · 部分交付 {batch.partial || 0} · 失败／缺件 {batch.failed_or_missing || 0} · 待复核 {batch.final_needs_review || 0}</p><small>台账更新：{time(batch.updated_at || null)}；遍历完成不等于全部转换成功。</small>{batch.stale && <p className="bad-text">台账已超过 15 分钟未更新，请检查任务是否仍在运行。</p>}</> : <p>{batch?.message || "暂无批量进度记录"}</p>}</div></details>}
    </>}
  </section>
}
export function loadSimpleStatus(): Promise<SimpleStatusResponse> { return api("/api/simple-status") }
