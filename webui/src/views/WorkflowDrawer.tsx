import { api, postApi } from "../lib/api"
import { useEffect, useRef, useState } from "react"
import { ArrowLeft, X } from "lucide-react"
import { time, size } from "../App"
import { MarkdownPreview } from "./MarkdownPreview"
import { ClassificationEditor } from "./ClassificationEditor"
import { pollDelay } from "../lib/polling"

type Delivery = { status: string; expected: number; successful: number; unsupported: number; failed: number; index_status: string; classification_status: string; source_review_reason?: string | null; reason: string | null }
type Detail = {
  recovery?: { stage: string; reason: string | null; next_step: string }
  source_type?: string; internal_category?: string | null; external_issuer?: string | null
  id: number | null; manifest_id: number | null; title: string; archive_status?: string; archive_error?: string | null; failure_stage?: string | null
  no_attachment_confirmed?: boolean; delivery: Delivery | null; delivery_status?: string; can_retry?: boolean; can_retry_archive?: boolean; retry_blocked_reason?: string | null
  files: { id: number; name: string; role: string; status: string; markdown_status?: string | null; size_bytes: number | null; sha256: string | null; verified_at: string | null; download_url: string | null }[]
  documents: { id: number; name: string; kind: string; relpath: string; status: string; engine: string; error_code: string | null; error: string | null; generated_at: string | null }[]
  tasks: { id: number; stage: string; status: string; error: string | null; error_code: string | null; attempts: number; next_retry_at: string | null; updated_at: string | null }[]
}
const LABELS: Record<string, string> = { downloaded: "原件已验证", no_attachment: "无附件", download_failed: "归档失败", partial: "部分完成", auth_required: "需要登录 OA", depth_limit_reached: "达到层级上限，需人工核对", discovered: "等待归档", pending_download: "等待下载", processing: "处理中", scanning: "扫描中", skipped: "已排除", verified: "已验证", success: "已生成", failed: "失败", queued: "已排队", pending: "待处理", completed: "已完成", running: "处理中", classified: "已分类", needs_review: "待复核", excluded: "已排除", unknown: "尚未分类", unsupported: "不支持转换", attachment_inventory: "核对附件", parse: "转换正文", source_publish: "生成 Markdown", classify: "分类", index_publish: "核对附件交付", archive_verify: "校验原件", done_capture_and_archive: "采集原件" }
export const workflowLabel = (value: string) => LABELS[value] || "状态待确认"

export function WorkflowDrawer({ kind, id, close, refresh, onRelated, onReturn, returnLabel }: { kind: "done" | "markdown"; id: number; close: () => void; refresh: () => Promise<void>; onRelated: (id: number) => void; onReturn?: () => void; returnLabel?: string }) {
  const [detail, setDetail] = useState<Detail | null>(null)
  const [error, setError] = useState("")
  const [feedback, setFeedback] = useState<{ text: string; failed?: boolean } | null>(null)
  const [busy, setBusy] = useState(false)
  const [preview, setPreview] = useState<{ id: number; content?: { text: string; truncated: boolean }; error?: string } | null>(null)
  const previewVersion = useRef(0)
  const previewHeading = useRef<HTMLHeadingElement>(null)
  const previewTrigger = useRef<HTMLButtonElement | null>(null)
  const ref = useRef<HTMLElement>(null)
  const closeRef = useRef(close); closeRef.current = close
  const serial = useRef(0)
  const failures = useRef(0)
  const inFlight = useRef(false)
  const active = useRef(true)
  const [showSource, setShowSource] = useState(false)
  async function load() {
    if (inFlight.current) return
    inFlight.current = true
    const version = ++serial.current
    try {
      const result = await api<Detail>(kind === "done" ? `/api/done-archives/${id}` : `/api/markdown-outputs/items/${id}`)
      if (version === serial.current) { setDetail(result); setError(""); failures.current = 0; active.current = result.tasks.some(task => ["queued", "local_queued", "running"].includes(task.status)) }
    } catch (reason) { if (version === serial.current) { failures.current++; setError(reason instanceof Error ? reason.message : "读取详情失败") } }
    finally { inFlight.current = false }
  }
  useEffect(() => {
    let disposed = false
    let timer: number
    const tick = async () => {
      if (!document.hidden) await load()
      if (!disposed) timer = window.setTimeout(() => void tick(), pollDelay(active.current, failures.current))
    }
    void tick()
    return () => { disposed = true; serial.current++; window.clearTimeout(timer) }
  }, [kind, id])
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null
    const overflow = document.body.style.overflow
    document.body.style.overflow = "hidden"
    ref.current?.focus()
    const key = (event: KeyboardEvent) => {
      if (event.key === "Escape") closeRef.current()
      if (event.key === "Tab") {
        const controls = Array.from(ref.current?.querySelectorAll<HTMLElement>('button:not(:disabled), a[href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), summary, [tabindex="0"]') || []).filter(control => control.getClientRects().length > 0)
        const first = controls[0], last = controls[controls.length - 1]
        if (event.shiftKey && (document.activeElement === first || document.activeElement === ref.current)) { event.preventDefault(); last?.focus() }
        else if (!event.shiftKey && (document.activeElement === last || document.activeElement === ref.current)) { event.preventDefault(); first?.focus() }
      }
    }
    document.addEventListener("keydown", key)
    return () => { document.body.style.overflow = overflow; document.removeEventListener("keydown", key); previous?.focus() }
  }, [])
  async function retry() {
    if (!detail || busy) return
    setBusy(true); setFeedback(null)
    try {
      const result = await postApi<{ enqueued: boolean }>(kind === "done" ? `/api/done-archives/${id}/retry-archive` : `/api/markdown-outputs/items/${id}/retry`)
      setFeedback({ text: result.enqueued ? "任务已提交，进度会自动更新。" : "已有任务在队列中，可继续查看进度。" })
      await load(); await refresh()
    } catch (reason) { setFeedback({ text: reason instanceof Error ? reason.message : "操作失败", failed: true }) }
    finally { setBusy(false) }
  }
  useEffect(() => {
    if (preview?.id !== undefined) previewHeading.current?.focus()
  }, [preview?.id])
  function closePreview() {
    previewVersion.current++
    setPreview(null)
    previewTrigger.current?.focus()
  }
  async function showPreview(exportId: number, trigger?: HTMLButtonElement) {
    if (trigger) previewTrigger.current = trigger
    const version = ++previewVersion.current
    setPreview({ id: exportId })
    setShowSource(false)
    try {
      const content = await api<{ text: string; truncated: boolean }>(`/api/markdown-outputs/documents/${exportId}/content`)
      if (version === previewVersion.current) setPreview({ id: exportId, content })
    } catch (reason) {
      if (version === previewVersion.current) setPreview({ id: exportId, error: reason instanceof Error ? reason.message : "预览失败" })
    }
  }
  const unfinished = detail?.files.filter(file => file.markdown_status && file.markdown_status !== "已生成 Markdown") ?? []
  return <div className="drawer-layer">
    <button className="drawer-scrim" aria-label="关闭详情" onClick={close}/>
    <aside className="drawer workflow-drawer" role="dialog" aria-modal="true" aria-label={kind === "done" ? "原件归档详情" : "Markdown 交付详情"} tabIndex={-1} ref={ref}>
      <header><div><small>{kind === "done" ? "原件归档" : "Markdown 交付"}</small><h2>{detail?.title || "正在读取详情"}</h2></div><button className="icon-button" title="关闭" onClick={close}><X size={18}/></button></header>
      <div className="drawer-body">
        {onReturn && <button className="simple-link" onClick={onReturn}><ArrowLeft size={16}/> {returnLabel}</button>}
        {error && <div className="error-banner" role="alert"><span>{error}</span><button onClick={() => void load()}>重试读取详情</button></div>}
        {!detail && !error && <p role="status">正在读取事项详情…</p>}
        {feedback && <p className={feedback.failed ? "error-banner" : "settings-message"} role={feedback.failed ? "alert" : "status"}>{feedback.text}</p>}
        {detail && <>
          <div className="detail-grid">
            {detail.archive_status && <div className="info"><span>原件归档</span><strong>{detail.archive_status === "no_attachment" ? detail.no_attachment_confirmed ? "已核验无附件" : "未发现附件，待核实" : workflowLabel(detail.archive_status)}</strong></div>}
            {detail.delivery && <><div className="info"><span>Markdown</span><strong>{detail.delivery_status}</strong></div><div className="info"><span>附件交付</span><strong>{detail.delivery.successful} / {detail.delivery.expected}</strong></div><div className="info"><span>分类</span><strong>{workflowLabel(detail.delivery.classification_status)}</strong></div>{detail.delivery.index_status !== "not_required" && <div className="info"><span>事项索引</span><strong>{workflowLabel(detail.delivery.index_status)}</strong></div>}</>}
          </div>
          {detail.recovery ? <section className="settings-message" aria-label="处理原因和下一步">
            <strong>{detail.recovery.stage}</strong>
            <p>{detail.archive_error || detail.recovery.reason || detail.delivery?.reason}</p>
            <p>下一步：{detail.recovery.next_step}</p>
          </section> : (detail.archive_error || detail.delivery?.reason) && <p className="settings-message">{detail.archive_error || detail.delivery?.reason}</p>}
          {kind === "markdown" && unfinished.length > 0 && <section aria-label="尚未生成有效 Markdown 的附件">
            <h3>尚未生成有效 Markdown 的附件 ({unfinished.length})</h3>
            {unfinished.map(file => <div className="evidence-row" key={file.id}>
              <strong>{file.name}</strong><span>{file.markdown_status}</span>
              {file.download_url && <a href={file.download_url}>下载原件</a>}
            </div>)}
          </section>}
          <div className="workflow-actions">
            {(kind === "done" ? detail.can_retry_archive : detail.can_retry) && <button disabled={busy || !!error} onClick={() => void retry()}>{busy ? "正在提交…" : kind === "done" ? "重试归档" : detail.delivery?.status === "complete" ? "重新生成本地交付" : "重试本地交付"}</button>}
            {(kind === "done" ? detail.id : detail.manifest_id) != null && <button onClick={() => onRelated((kind === "done" ? detail.id : detail.manifest_id)!)}>{kind === "done" ? "查看 Markdown 交付" : "查看原件归档"}</button>}
          </div>
          {kind === "markdown" && detail.id !== null && detail.delivery?.classification_status !== "excluded" && <ClassificationEditor itemId={detail.id} sourceType={detail.source_type || "unknown"} category={detail.internal_category || null} issuer={detail.external_issuer || null} onSaved={async () => { await load(); await refresh() }}/>}
          {kind === "markdown" && detail.retry_blocked_reason && <p>{detail.retry_blocked_reason}</p>}
          {kind === "done" ? <>
            <h3>原件清单</h3>
            {detail.files.map(file => <div className="evidence-row" key={file.id}>
              <strong>{file.name}</strong><span>{workflowLabel(file.status)} · {size(file.size_bytes)}</span>
              <small>校验时间：{time(file.verified_at)}</small>
              {file.download_url && <a href={file.download_url}>下载原件</a>}
              <details><summary>校验摘要</summary><code>{file.sha256 || "尚无校验记录"}</code></details>
            </div>)}
            {!detail.files.length && <p>尚无已登记的原件。</p>}
          </> : <>
            <h3>输出文件</h3>
            {detail.documents.map(doc => <div key={doc.id}>
              <div className="evidence-row">
                <strong>{doc.name}</strong><span>{workflowLabel(doc.status)}</span><details className="document-technical"><summary>文件路径与引擎</summary><small>{doc.relpath} · {doc.engine}</small></details>
                {doc.error && <p>{doc.error}</p>}
                {doc.status === "success" && <div className="workflow-actions">
                  <button aria-expanded={preview?.id === doc.id} onClick={event => preview?.id === doc.id ? closePreview() : void showPreview(doc.id, event.currentTarget)}>预览 {doc.kind === "item_index" ? "索引" : "正文"}</button>
                  <a href={`/api/markdown-outputs/documents/${doc.id}/download`}>下载 Markdown</a>
                </div>}
              </div>
              {preview?.id === doc.id && <section className="evidence-row" aria-label="Markdown 预览">
                <h3 tabIndex={-1} ref={previewHeading}>Markdown 预览</h3>
                <div className="workflow-actions">
                  <button onClick={closePreview}>收起预览</button>
                  {preview.content && <button onClick={() => setShowSource(value => !value)}>{showSource ? "阅读视图" : "查看源码"}</button>}
                </div>
                {preview.error ? <p role="alert">{preview.error} <button onClick={() => { previewHeading.current?.focus(); void showPreview(doc.id) }}>重试预览</button></p>
                  : !preview.content ? <p role="status">正在读取 Markdown…</p>
                  : <>
                    {preview.content.truncated && <p>仅显示前 200,000 字符，可下载完整文件。</p>}
                    {showSource ? <pre className="markdown-preview">{preview.content.text}</pre> : <MarkdownPreview text={preview.content.text}/>}
                  </>}
              </section>}
            </div>)}
            {!detail.documents.length && <p>尚未生成输出文件。</p>}
          </>}
          <details className="drawer-history"><summary>处理记录 ({detail.tasks.length})</summary>{detail.tasks.map(task => <div className="evidence-row" key={task.id}><strong>{workflowLabel(task.stage)} · {workflowLabel(task.status)}</strong><small>最近更新：{time(task.updated_at)} · 已尝试 {task.attempts} 次</small>{task.error && <p>{task.error}</p>}{task.next_retry_at && <small>下次重试：{time(task.next_retry_at)}</small>}</div>)}{!detail.tasks.length && <p>暂无处理任务。</p>}</details>
        </>}
      </div>
    </aside>
  </div>
}
