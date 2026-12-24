import { useEffect, useRef, useState } from "react"
import { api } from "../lib/api"
import { pollDelay } from "../lib/polling"
import { Badge, time, type ScheduleData } from "../components/shared"

type Run = ScheduleData["recent_runs"][number]
const STAGES: Record<string, string> = {
  scheduled_bootstrap: "首次同步", scheduled_hourly: "定时扫描", scheduled_nightly: "夜间同步",
}
const STATES: Record<string, string> = {
  queued: "等待执行", running: "执行中", completed: "已完成", success: "成功",
  failed: "失败", auth_required: "需要登录", partial: "部分完成", interrupted: "已中断",
}

export function TaskHistory() {
  const [runs, setRuns] = useState<Run[] | null>(null)
  const [error, setError] = useState("")
  const [stage, setStage] = useState("")
  const refresh = useRef<(() => void) | null>(null)
  useEffect(() => {
    let live = true
    let timer: number | undefined
    let failures = 0
    let activeAbort: AbortController | null = null
    const read = async () => {
      window.clearTimeout(timer)
      if (!document.hidden) {
        activeAbort?.abort()
        const abort = new AbortController()
        activeAbort = abort
        try {
          const result = await api<ScheduleData>("/api/schedule/status?limit=50", abort.signal)
          if (!live || abort.signal.aborted) return
          if (!Array.isArray(result.recent_runs)) throw new Error("运行记录接口未返回有效数据")
          setRuns(result.recent_runs)
          setError("")
          failures = 0
        } catch (reason) {
          if (!live || abort.signal.aborted) return
          setError(reason instanceof Error ? reason.message : "读取运行记录失败")
          failures++
        }
      }
      if (live) timer = window.setTimeout(() => void read(), pollDelay(false, failures))
    }
    refresh.current = () => {
      failures = 0
      void read()
    }
    void read()
    return () => {
      live = false
      refresh.current = null
      activeAbort?.abort()
      window.clearTimeout(timer)
    }
  }, [])

  const visible = runs?.filter(run => !stage || run.stage === stage)
  return <section aria-labelledby="task-history" className="simple-card">
    <header><strong id="task-history">定时任务历史</strong><span>最近 50 条</span></header>
    <div className="simple-card-body">
      <div className="filter-row">
        <label>任务类型 <select value={stage} onChange={event => setStage(event.target.value)}>
          <option value="">全部</option>
          {Object.entries(STAGES).map(([value, label]) => <option value={value} key={value}>{label}</option>)}
        </select></label>
        <button type="button" onClick={() => refresh.current?.()}>刷新记录</button>
      </div>
      {error && <p role="alert" className="bad-text">{error}</p>}
      {!runs && !error && <p><output>正在读取运行记录…</output></p>}
      {visible?.length === 0 && <p>没有符合条件的运行记录。</p>}
      {!!visible?.length && <div className="table-wrap"><table>
        <thead><tr><th scope="col">任务</th><th scope="col">状态</th><th scope="col">开始时间</th><th scope="col">结束时间</th></tr></thead>
        <tbody>{visible.map(run => <tr key={run.run_key}>
          <td>{STAGES[run.stage] ?? run.stage}</td>
          <td><Badge tone={["failed", "auth_required", "interrupted"].includes(run.status) ? "bad" : ["completed", "success"].includes(run.status) ? "good" : "neutral"}>{STATES[run.status] ?? run.status}</Badge></td>
          <td>{time(run.started_at)}</td><td>{time(run.finished_at)}</td>
        </tr>)}</tbody>
      </table></div>}
    </div>
  </section>
}
