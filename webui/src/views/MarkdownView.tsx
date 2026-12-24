import { useState } from "react"
import { postApi } from "../lib/api"
import { Search } from "lucide-react"
import { time } from "../components/shared"
import { WorkflowDrawer } from "./WorkflowDrawer"
import { ManagementFilters } from "../components/ManagementFilters"

export type MarkdownItem = {
  id: number; title: string; source_type: string; internal_category: string | null; external_issuer: string | null
  archive_category_id?: string | null
  markdown_count: number; delivery_status: string; index_relpath: string | null; source_relpath: string | null; updated_at: string | null
  delivery: { successful: number; expected: number; unsupported: number; failed: number; status: string; reason?: string | null; source_review_reason?: string | null }
}
const SOURCE_LABELS: Record<string,string> = {SELF:"本公司资料",GROUP:"集团及成员企业",EXTERNAL:"外部机构来文",PUBLICATION:"刊物与学习资料",UNKNOWN:"待确认",EXCLUDED:"已排除"}

export function MarkdownView({ rows, total, page, setPage, query, setQuery, filter, setFilter, selectedId, onSelect, refresh, onArchive, onSearch, currentResults, onReturn, returnLabel, resultsPending = false }: {
  resultsPending?: boolean
  onReturn?: () => void
  returnLabel?: string
  rows: MarkdownItem[]; total: number; page: number; setPage: (page: number) => void
  query: string; setQuery: (query: string) => void; filter: string; setFilter: (filter: string) => void
  selectedId: number | string | null; onSelect: (id: number | null) => void; refresh: () => Promise<void>; onArchive: (id: number) => void; onSearch: () => void; currentResults: boolean
}) {
  const pages = Math.max(1, Math.ceil(total / 50))
  const [selected, setSelected] = useState<number[]>([])
  const [retrying, setRetrying] = useState(false)
  const [feedback, setFeedback] = useState<{ scope: string; submitted: number; existing: number; errors: { id: number; message: string }[] } | null>(null)
  const selectionKey = JSON.stringify([page, query, filter])
  const [selectionScope, setSelectionScope] = useState(selectionKey)
  if (selectionScope !== selectionKey) {
    setSelectionScope(selectionKey)
    setSelected([])
    setFeedback(null)
  }

  const retryable = currentResults ? rows.filter(row => ["failed", "partial"].includes(row.delivery.status)) : []
  const candidates = retryable.filter(row => selected.includes(row.id))
  const toggle = (id: number) => setSelected(current => current.includes(id) ? current.filter(value => value !== id) : [...current, id])

  async function retrySelected() {
    setRetrying(true)
    setFeedback(null)
    const result = { scope: selectionKey, submitted: 0, existing: 0, errors: [] as { id: number; message: string }[] }
    try {
      for (const item of candidates) {
        try {
          const task = await postApi<{ enqueued: boolean }>(`/api/markdown-outputs/items/${item.id}/retry`)
          if (task.enqueued) result.submitted++
          else result.existing++
          setSelected(current => current.filter(id => id !== item.id))
        } catch (reason) {
          result.errors.push({ id: item.id, message: `${item.title}：${reason instanceof Error ? reason.message : "提交失败"}` })
        }
      }
      setFeedback(result)
      await refresh()
    } finally {
      setRetrying(false)
    }
  }
  return <section>
    <div className="section-toolbar"><div><h2>文档处理清单</h2><p>附件转成 Markdown 后，来源仍可能待核对。这里分别显示转换数量和待处理原因。</p></div><button type="button" className="export-button" onClick={onSearch}><Search size={16}/>查找已交付文档</button></div>
    <div className="filter-row"><label className="search"><Search size={17}/><input aria-label="搜索 Markdown 事项" value={query} onChange={e => setQuery(e.target.value)} placeholder="搜索标题或发文单位"/></label><details className="advanced-filter"><summary>更多筛选{filter.startsWith("category:") ? " · 已按来源筛选" : ""}</summary><select aria-label="Markdown 状态或来源分类" value={filter} onChange={e => setFilter(e.target.value)}><optgroup label="交付状态">{[["", "全部"], ["pending", "待处理"], ["working", "处理中"], ["complete", "完整交付"], ["partial", "部分交付"], ["failed", "交付失败"], ["needs_review", "待复核"], ["excluded", "已排除"]].map(([value,label]) => <option key={value} value={value}>{label}</option>)}</optgroup><optgroup label="来源分类">{Object.entries(SOURCE_LABELS).filter(([key]) => key !== "EXCLUDED").map(([key,label]) => <option key={key} value={`category:${key}`}>{label}</option>)}</optgroup></select></details></div>
    <ManagementFilters resultsPending={resultsPending} choices={[["", "全部"], ["needs_review", "待复核"], ["partial", "部分交付"], ["failed", "交付失败"], ["complete", "完整交付"]]} filter={filter} onFilter={setFilter} total={total} query={query} onClear={() => { setQuery(""); setFilter("") }}/>
    {retryable.length > 0 && <div className="filter-row" aria-label="批量重试">
      <button type="button" disabled={retrying} onClick={() => setSelected(candidates.length === retryable.length ? [] : retryable.map(row => row.id))}>{candidates.length === retryable.length ? "取消全选" : "选择本页失败或部分交付"}</button>
      <button type="button" disabled={retrying || !candidates.length} onClick={() => void retrySelected()}>{retrying ? "正在提交…" : `批量重试 (${candidates.length})`}</button>
    </div>}
    {feedback?.scope === selectionKey && <output className="notice"><span>已提交 {feedback.submitted} 项，已有任务 {feedback.existing} 项，提交失败 {feedback.errors.length} 项。
      {!!feedback.errors.length && feedback.errors.map(({ id, message }) => <span className="delivery-row-reason" key={id}>{message}</span>)}
    </span></output>}
    {!resultsPending && <>
    <div className="table-wrap"><table><thead><tr>{!!retryable.length && <th scope="col" className="retry-selection">选择</th>}<th>事项</th><th>分类</th><th>附件交付</th><th>交付状态与原因</th><th>最近更新</th></tr></thead><tbody>
      {rows.map(row => <tr key={row.id} className="item-row">{!!retryable.length && <td className="retry-selection">{["failed", "partial"].includes(row.delivery.status) && <input type="checkbox" aria-label={`选择重试 ${row.title}`} checked={selected.includes(row.id)} disabled={retrying} onChange={() => toggle(row.id)}/>}</td>}<td className="title-cell"><button type="button" className="row-open" onClick={() => onSelect(row.id)}><strong>{row.title}</strong><span className="sr-only">，查看交付详情</span><small className="mobile-row-status">{row.delivery_status} · 附件 {row.delivery?.successful ?? row.markdown_count} / {row.delivery?.expected ?? "—"}</small></button></td><td>{SOURCE_LABELS[row.archive_category_id || ""] || (row.source_type === "internal" ? row.internal_category || "内部" : row.source_type === "external" ? row.external_issuer || "外部" : "待分类")}</td><td>{row.delivery?.successful ?? row.markdown_count} / {row.delivery?.expected ?? "—"}{!!row.delivery?.failed && <small className="delivery-row-reason">转换失败 {row.delivery.failed} 份</small>}{!!row.delivery?.unsupported && <small> · 不支持 {row.delivery.unsupported}</small>}</td><td><strong>{row.delivery_status}</strong>{(row.delivery.source_review_reason || row.delivery.reason) && <small className="delivery-row-reason">{row.delivery.source_review_reason || row.delivery.reason}</small>}</td><td>{time(row.updated_at)}</td></tr>)}
      {!rows.length && <tr><td colSpan={5} className="empty">没有符合条件的 Markdown 事项</td></tr>}
    </tbody></table></div>
    <div className="pagination"><button type="button" disabled={page <= 1} onClick={() => setPage(page - 1)}>上一页</button><span>第 {page}/{pages} 页 · 共 {total.toLocaleString()} 项</span><button type="button" disabled={page >= pages} onClick={() => setPage(page + 1)}>下一页</button></div>
    </>}
    {selectedId !== null && <WorkflowDrawer key={selectedId} kind="markdown" id={selectedId} close={() => onSelect(null)} refresh={refresh} onRelated={onArchive} onReturn={onReturn} returnLabel={returnLabel}/>}
  </section>
}
