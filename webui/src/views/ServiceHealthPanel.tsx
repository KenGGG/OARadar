import { useEffect, useState } from "react"
import { api } from "../lib/api"

type Service = { name: string; owner: string; state: string; heartbeat_at: string | null; next_run_at: string | null; last_success_at: string | null; reason: string }
const states: Record<string, string> = { running: "运行中", heartbeat_only: "心跳正常，进程核验受限", stopped: "已停止", stale: "心跳过期", unknown: "状态待确认", not_registered: "未登记" }
const date = (value: string | null) => value ? new Date(value).toLocaleString("zh-CN", { hour12: false }) : "暂无记录"
export function ServiceHealthPanel() {
  const [services, setServices] = useState<Service[]>([])
  const [error, setError] = useState("")
  const [classification, setClassification] = useState<{ revision: string; last_batch: Record<string, number>; totals: Record<string, number> } | null>(null)
  useEffect(() => {
    let disposed = false
    const load = async () => {
      try { const result = await api<{ services: Service[]; classification: typeof classification }>("/api/service-health"); if (!disposed) { setServices(result.services); setClassification(result.classification); setError("") } }
      catch { if (!disposed) setError("后台状态读取失败，请刷新重试") }
    }
    void load()
    const timer = window.setInterval(() => { if (!document.hidden) void load() }, 15000)
    return () => { disposed = true; window.clearInterval(timer) }
  }, [])
  return <details className="simple-card"><summary>后台服务与分类优化</summary><div className="simple-card-body">
    {error && <p role="alert">{error}</p>}
    {classification && <div className="evidence-row"><strong>历史来源分类增量优化 · {classification.revision}</strong><p>本轮评估 {classification.last_batch.evaluated} 项，改善 {classification.last_batch.improved} 项，保留 {classification.last_batch.unchanged} 项，冲突 {classification.last_batch.conflict} 项，失败 {classification.last_batch.failed} 项。</p><small>累计改善 {classification.totals.improved} 项；这是规则变化统计，不能代替人工验证的准确率。</small></div>}
    {services.map(service => <div className="evidence-row" key={`${service.owner}-${service.name}`}>
      <strong>{service.name} · {states[service.state] || "状态待确认"}</strong><p>{service.reason}</p>
      <small>管理程序：{service.owner} · 最近心跳：{date(service.heartbeat_at)}</small>
      <small>最近成功：{date(service.last_success_at)} · 下次运行：{date(service.next_run_at)}</small>
    </div>)}
  </div></details>
}
