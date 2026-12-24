import { useRef, useState } from "react"
import { ArrowRight, Search } from "lucide-react"
import { postApi } from "../lib/api"

const categories = [
  ["SELF", "本公司资料"],
  ["GROUP", "集团及成员企业"],
  ["EXTERNAL", "外部机构来文"],
  ["PUBLICATION", "刊物与学习资料"],
  ["UNKNOWN", "待确认"],
]

const initialCriteria = { query: "", category: "", tag: "" }
type Criteria = typeof initialCriteria
type Attempt = { criteria: Criteria; before: string | number | null }
type Result = { id: number | string; item_id: number | string; title: string; filename: string; category: string | null; tags: string[]; snippet: string }
type SearchPage = { items: Result[]; next_cursor: string | number | null; scanned: number; unavailable: number }

export function KnowledgeSearchView({ onOpenItem }: { onOpenItem: (itemId: number | string) => void }) {
  const [criteria, setCriteria] = useState(initialCriteria)
  const [submitted, setSubmitted] = useState<Criteria | null>(null)
  const [result, setResult] = useState<SearchPage | null>(null)
  const [loading, setLoading] = useState(false)
  const [failure, setFailure] = useState<{ attempt: Attempt; message: string } | null>(null)
  const inFlight = useRef(false)
  const hasCriteria = Object.values(criteria).some(value => value.trim())
  const draftChanged = submitted && Object.keys(criteria).some(key => criteria[key as keyof Criteria] !== submitted[key as keyof Criteria])

  async function search(next: Criteria, before: string | number | null = null) {
    if (inFlight.current) return
    inFlight.current = true
    setLoading(true)
    setFailure(null)
    try {
      const page = await postApi<SearchPage>("/api/markdown-search", { ...next, before })
      if (!page || !Array.isArray(page.items)) throw new Error("检索接口暂不可用，请检查本地 Web 服务版本")
      setSubmitted(next)
      setResult(previous => {
        if (before === null || !previous) return page
        // An export can move in the ranking between requests as the index changes.
        const items = new Map(previous.items.map(item => [String(item.id), item]))
        for (const item of page.items) items.set(String(item.id), item)
        return { ...page, items: Array.from(items.values()) }
      })
    } catch (reason) {
      setFailure({ attempt: { criteria: next, before }, message: reason instanceof Error ? reason.message : "无法读取本地检索结果" })
    } finally {
      inFlight.current = false
      setLoading(false)
    }
  }

  function clear() {
    setCriteria(initialCriteria)
    setSubmitted(null)
    setResult(null)
    setFailure(null)
  }

  return <section className="knowledge-search" aria-labelledby="knowledge-search-title">
    <div className="simple-card knowledge-controls">
      <header><Search size={18}/><h2 id="knowledge-search-title">查找附件正文</h2></header>
      <div className="simple-card-body">
        <form className="knowledge-form" onSubmit={event => { event.preventDefault(); if (hasCriteria) void search(criteria) }}>
          <label className="setting-field knowledge-query"><span>关键词</span><input value={criteria.query} maxLength={200} onChange={event => setCriteria({ ...criteria, query: event.target.value })} placeholder="搜索标题、文件名、来源、标签或正文"/></label>
          <div className="knowledge-actions">
            <button type="submit" className="button-primary" disabled={loading || !hasCriteria}><Search size={16}/>检索</button>
            {(hasCriteria || result || failure) && <button type="button" className="knowledge-secondary" disabled={loading} onClick={clear}>清除</button>}
          </div>
          <details className="knowledge-filters">
            <summary>按来源或标签筛选{criteria.category || criteria.tag.trim() ? " · 已选条件" : ""}</summary>
            <div className="knowledge-filter-fields">
          <label className="setting-field"><span>来源类别</span><select value={criteria.category} onChange={event => setCriteria({ ...criteria, category: event.target.value })}>
            <option value="">全部来源</option>
            {categories.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select></label>
          <label className="setting-field"><span>搜索标签</span><input value={criteria.tag} maxLength={80} onChange={event => setCriteria({ ...criteria, tag: event.target.value })} placeholder="输入完整标签"/></label>
            </div>
          </details>
        </form>
      </div>
    </div>
    {failure && <div className="error-banner" role="alert"><span>{failure.message}</span><button type="button" onClick={() => void search(failure.attempt.criteria, failure.attempt.before)}>重试检索</button></div>}
    <output className="knowledge-status">
      {loading && <span>正在检索本机附件…</span>}
      {result && <span>索引覆盖 {(result.scanned - result.unavailable).toLocaleString()} / {result.scanned.toLocaleString()} 份附件，已显示 {result.items.length.toLocaleString()} 条匹配结果。</span>}
      {draftChanged && <span>筛选条件有改动。再次检索后更新下方结果。</span>}
    </output>
    {result && result.items.length === 0 && <p className="knowledge-empty">
      {result.next_cursor ? "当前批次没有命中，可继续检索更多附件。" : "没有匹配的附件。可以调整条件后再检索。"}
    </p>}
    {!!result?.items.length && <ul className="knowledge-results" aria-label="检索结果">
      {result.items.map(item => <li key={item.id} className="knowledge-result">
        <div className="knowledge-identity">
          <strong>{item.filename}</strong><p>{item.title}</p>
          <div className="knowledge-metadata"><span className="status status-info">{categories.find(([value]) => value === item.category)?.[1] ?? "来源未记录"}</span>
            {item.tags.length > 0 && <span>{item.tags.join("、")}</span>}</div>
        </div>
        <p className="knowledge-snippet">{item.snippet || "按元数据匹配"}</p>
        <button type="button" className="knowledge-secondary" onClick={() => onOpenItem(item.item_id)}>查看事项 <ArrowRight size={14}/></button>
      </li>)}
    </ul>}
    {result?.next_cursor && submitted && <div className="pagination">
      <span className="muted">仍有更多附件可检索</span>
      <button type="button" disabled={loading || !!draftChanged} onClick={() => void search(submitted, result.next_cursor)}>继续检索</button>
    </div>}
  </section>
}
