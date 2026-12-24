import { useEffect, useState } from "react"
import { api } from "../lib/api"

type Version = { loaded_code_sha256?: string; schema_revision?: string }
type Service = Version & {
  name: string; owner: string; state: string; reason: string
  heartbeat_at: string | null; next_run_at: string | null; last_success_at: string | null
  run_date?: string; phase?: string; status?: string; last_error_code?: string; wait_reason?: string
}
type Health = {
  services: Service[]
  server_code?: Version
  disk_code_sha256?: string
  schema_revision?: string
  classification: {
    revision: string; last_batch: Record<string, number>; totals: Record<string, number>
    retry_pending?: number; review_required?: number; next_retry_at?: string
  } | null
}
const states: Record<string, string> = { running: "运行中", heartbeat_only: "心跳正常，进程核验受限", stopped: "已停止", stale: "心跳过期", unknown: "状态待确认", not_registered: "未登记" }
const phases: Record<string, string> = { inventory: "同步清单", download: "下载附件", finished: "本轮结束" }
const statuses: Record<string, string> = { maintenance: "维护中，暂停接收任务", migration_required: "数据库版本待升级", waiting: "等待中", syncing: "同步中", downloading: "下载中", delivery_queued: "交付已排队", failed: "任务失败", partial: "部分完成", auth_required: "需要重新登录", controller_error: "调度异常", paused: "已暂停", disabled: "未启用" }
const waits: Record<string, string> = { online_audit: "在线核验进行中", collection: "采集任务进行中", snapshot_changed: "清单已变化，等待重新同步", writer_busy: "等待数据库写入" }
const date = (value?: string | null) => value && Number.isFinite(Date.parse(value)) ? new Date(value).toLocaleString("zh-CN", { hour12: false }) : "暂无记录"

function VersionInfo({ version, health }: { version: Version; health: Health }) {
  const { loaded_code_sha256: code, schema_revision: schema } = version
  const changed = code && health.disk_code_sha256 && code !== health.disk_code_sha256
  const migrated = schema && health.schema_revision && schema !== health.schema_revision
  return <small className={changed || migrated ? "bad-text" : ""}>
    已加载代码 {code?.slice(0, 12) || "未知"}{changed && "（与磁盘版本不一致）"}
    {schema && <> · 启动时数据库版本 {schema}{migrated && "（与当前版本不一致）"}</>}
  </small>
}

export function ServiceHealthPanel() {
  const [health, setHealth] = useState<Health | null>(null)
  const [error, setError] = useState("")
  const classification = health?.classification
  useEffect(() => {
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    const load = async () => {
      try {
        if (document.hidden) return
        const result = await api<Health>("/api/service-health", controller.signal)
        if (!Array.isArray(result?.services)) throw new Error()
        if (!controller.signal.aborted) { setHealth(result); setError("") }
      } catch {
        if (!controller.signal.aborted) setError("后台状态读取失败，请刷新重试")
      } finally {
        if (!controller.signal.aborted) timer = setTimeout(load, 15000)
      }
    }
    void load()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [])
  return <details className="simple-card"><summary>后台服务与分类优化</summary><div className="simple-card-body">
    {error && <p role="alert">{error}</p>}
    {health?.server_code && <div className="evidence-row">
      <strong>Web 服务 · 当前版本</strong>
      <p>磁盘代码 {health.disk_code_sha256?.slice(0, 12) || "未知"} · 数据库版本 {health.schema_revision || "未知"}</p>
      <VersionInfo version={health.server_code} health={health}/>
    </div>}
    {classification && <div className="evidence-row"><strong>历史来源分类增量优化 · {classification.revision}</strong>
      <p>本轮评估 {classification.last_batch.evaluated} 项，改善 {classification.last_batch.improved} 项，保留 {classification.last_batch.unchanged} 项，冲突 {classification.last_batch.conflict} 项，失败 {classification.last_batch.failed} 项。</p>
      {classification.retry_pending != null && <p>待重试 {classification.retry_pending} 项 · 需人工复核 {classification.review_required} 项{classification.next_retry_at && <> · 最早重试时间 {date(classification.next_retry_at)}</>}</p>}
      <small>累计改善 {classification.totals.improved} 项。此处统计规则变化，准确率需人工验证。</small>
    </div>}
    {health?.services.map(service => <div className="evidence-row" key={service.owner + service.name}>
      <strong>{service.name} · {states[service.state] || "状态待确认"}</strong><p>{service.reason}</p>
      {(service.status === "maintenance" || service.status === "migration_required") && <p className="bad-text">{statuses[service.status]}</p>}
      {service.owner === "daily_done" && service.status && <>
        <p>调度日期 {service.run_date || "未知"} · {phases[service.phase || ""] || "阶段待确认"} · {statuses[service.status] || "任务状态待确认"}</p>
        {service.wait_reason && <p>{waits[service.wait_reason] || "等待资源可用"}</p>}
        {service.last_error_code && <p className="bad-text">最近错误代码 {service.last_error_code}</p>}
      </>}
      <small>管理程序 {service.owner} · 最近心跳 {date(service.heartbeat_at)}</small>
      <small>最近成功 {date(service.last_success_at)} · 下次运行 {date(service.next_run_at)}</small>
      {(service.loaded_code_sha256 || service.schema_revision) && <VersionInfo version={service} health={health}/>}
    </div>)}
  </div></details>
}
