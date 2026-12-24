import { api, postApi, setUnauthorizedHandler } from "./lib/api"
import { pollDelay } from "./lib/polling"
import { useCallback, useEffect, useRef, useState } from "react"
import {
  Activity, ArrowLeft, Bell, BookOpen, Download, ListFilter, Search, CircleAlert, FileText, LayoutDashboard, Menu, RefreshCw, Settings as SettingsIcon, ShieldCheck, X,
} from "lucide-react"
import type { SettingsData } from "./components/shared"
import type { SimpleDoneFilter, SimpleDoneItem, SimpleDonePage, SimpleStatusResponse } from "./types/simple-status"
import { SimpleOverviewView } from "./views/SimpleOverviewView"
import { SimpleDoneView } from "./views/SimpleDoneView"
import { SimpleSettingsView } from "./views/SimpleSettingsView"
import { PendingView, type PendingRow } from "./views/PendingView"
import { MarkdownView, type MarkdownItem } from "./views/MarkdownView"
import { DoneCollectionPanel } from "./views/DoneCollectionPanel"
import { TitleScreeningPanel } from "./views/TitleScreeningPanel"
import { KnowledgeSearchView } from "./views/KnowledgeSearchView"
import { TaskHistory } from "./views/TaskHistory"

type View = "overview" | "collection" | "tasks" | "screening" | "pending" | "done" | "markdown" | "search" | "settings"

const NAV = [
  { id: "overview", group: "工作台", label: "工作台", icon: LayoutDashboard, description: "查看各环节进度，优先处理阻塞和异常" },
  { id: "collection", group: "采集与处理", label: "OA 采集", icon: Download, description: "检查 OA 会话，同步已办清单并下载原件" },
  { id: "tasks", group: "采集与处理", label: "任务监控", icon: Activity, description: "查看同步、核验、转换进度与运行记录" },
  { id: "screening", group: "采集与处理", label: "附件筛选", icon: ListFilter, description: "复核标题筛选结果和附件下载范围" },
  { id: "markdown", group: "采集与处理", label: "解析与来源", icon: FileText, description: "查看解析和交付结果，复核来源分类并处理异常" },
  { id: "search", group: "资料与通知", label: "知识检索", icon: Search, description: "查询本地已交付文档，按来源和标签缩小范围" },
  { id: "done", group: "资料与通知", label: "已办原件", icon: BookOpen, description: "查阅归档原件、下载状态和对应文档" },
  { id: "pending", group: "资料与通知", label: "待办通知", icon: Bell, description: "查看摘要与投递结果，处理失败或待核对的通知" },
  { id: "settings", group: "系统", label: "系统设置", icon: SettingsIcon, description: "管理本地处理规则、通知、输出目录和服务" },
] as const
const CORE_VIEWS: View[] = ["overview", "collection", "markdown", "search"]

type Route = { view: View; page: number; query: string; filter: string; selected: number | string | null }
function readRoute(): Route {
  const params = new URLSearchParams(window.location.hash.replace(/^#/, ""))
  const view = params.get("view") as View
  const item = params.get("item")
  const positive = (v: string | null) => v && /^\d+$/.test(v) && Number(v) > 0 ? Number(v) : null
  return { view: NAV.some(n => n.id === view) ? view : "overview", page: positive(params.get("page")) || 1, query: params.get("query") || "", filter: params.get("filter") || "", selected: item && /^\d+$/.test(item) && !Number.isSafeInteger(Number(item)) ? item : positive(item) }
}
function routeHash(route: Route) {
  const params = new URLSearchParams({ view: route.view })
  if (route.page > 1) params.set("page", String(route.page))
  if (route.query) params.set("query", route.query)
  if (route.filter) params.set("filter", route.filter)
  if (route.selected) params.set("item", String(route.selected))
  return `#${params}`
}

function requestView(view: View): View {
  // Both dashboards render the same status snapshot.
  return view === "tasks" ? "overview" : view
}

type WorkflowOrigin = { position: number; view: View }
type WorkflowHistory = { position: number; origin?: WorkflowOrigin }

function readWorkflowHistory(): WorkflowHistory {
  return window.history.state?.oaradar ?? { position: 0 }
}

export function App() {
  const [route, setRoute] = useState<Route>(readRoute)
  const { view, page, query, filter, selected } = route
  const routeRef = useRef(route)
  const [entry, setEntry] = useState(readWorkflowHistory)
  const entryRef = useRef(entry)
  const originFocus = useRef(new Map<number, HTMLElement>())
  const restoringFocus = useRef(false)
  const heading = useRef<HTMLHeadingElement>(null)
  const [searchVisited, setSearchVisited] = useState(view === "search")
  const origin = entry.origin
  const returnLabel = origin ? `返回${NAV.find(item => item.id === origin.view)?.label ?? "上一步"}` : undefined
  const returnToOrigin = origin ? () => {
    if (dirty.current && !window.confirm("设置尚未保存，是否离开？")) return
    dirty.current = false
    window.history.go(origin.position - entry.position)
  } : undefined
  useEffect(() => {
    if (view === "search") setSearchVisited(true)
  }, [view])
  const dirty = useRef(false)
  const onDirtyChange = useCallback((value: boolean) => { dirty.current = value }, [])
  const [mobileNav, setMobileNav] = useState(false)
  useEffect(() => {
    if (!mobileNav) return
    const previous = document.activeElement as HTMLElement | null
    const overflow = document.body.style.overflow
    document.body.style.overflow = "hidden"
    const sidebar = document.getElementById("primary-sidebar")
    sidebar?.querySelector<HTMLButtonElement>("button")?.focus()
    const key = (event: KeyboardEvent) => {
      if (event.key === "Escape") { event.preventDefault(); setMobileNav(false) }
      if (event.key === "Tab") {
        const buttons = Array.from(sidebar?.querySelectorAll<HTMLElement>("button, summary") || []).filter(control => control.getClientRects().length > 0)
        const first = buttons[0]
        const last = buttons[buttons.length - 1]
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus() }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus() }
      }
    }
    document.addEventListener("keydown", key)
    return () => { document.body.style.overflow = overflow; document.removeEventListener("keydown", key); previous?.focus() }
  }, [mobileNav])
  const [loading, setLoading] = useState(false)
  const loadingRef = useRef(false)
  loadingRef.current = loading
  const [loadedRoute, setLoadedRoute] = useState("")
  const dataView = requestView(view)
  const managesOwnData = view === "collection" || view === "screening" || view === "search"
  const requestKey = routeHash({ view: dataView, page, query, filter, selected: null })
  const ready = loadedRoute === requestKey
  useEffect(() => {
    if (!ready || !restoringFocus.current) return
    restoringFocus.current = false
    const trigger = originFocus.current.get(entry.position)
    originFocus.current.delete(entry.position)
    if (trigger?.isConnected) trigger.focus()
    else if (selected === null) heading.current?.focus()
  }, [ready, entry.position, selected])
  const sameView = new URLSearchParams(loadedRoute.slice(1)).get("view") === dataView
  const [error, setError] = useState("")
  const [search, setSearch] = useState(query)

  const failures = useRef(0)
  const [auth, setAuth] = useState<boolean | null>(null)
  useEffect(() => {
    setUnauthorizedHandler(() => setAuth(false))
    return () => setUnauthorizedHandler(null)
  }, [])

  const [token, setToken] = useState("")
  const [simpleStatus, setSimpleStatus] = useState<SimpleStatusResponse | null>(null)
  const [done, setDone] = useState<SimpleDoneItem[]>([])
  const [total, setTotal] = useState(0)
  const [doneMetrics, setDoneMetrics] = useState<SimpleDonePage["metrics"]>({ oa_done_total: 0, downloaded_items: 0, verified_attachments: 0 })
  const [settings, setSettings] = useState<SettingsData | null>(null)
  const [pending, setPending] = useState<PendingRow[]>([])
  const [markdown, setMarkdown] = useState<MarkdownItem[]>([])
  const requestSerial = useRef(0)
  const controller = useRef<AbortController | null>(null)

  const changeRoute = useCallback((patch: Partial<Route>, replace = false, resetOrigin = false) => {
    const current = routeRef.current
    const viewChanged = !!patch.view && patch.view !== current.view
    if (viewChanged && dirty.current && !window.confirm("设置尚未保存，离开后将丢失修改。是否离开？")) return
    const next = { ...current, ...patch }
    const currentEntry = entryRef.current
    const origin = resetOrigin ? undefined : viewChanged ? { position: currentEntry.position, view: current.view } : currentEntry.origin
    if (viewChanged && !resetOrigin && document.activeElement instanceof HTMLElement) {
      // Search remains mounted, so its exact result action can regain focus on return.
      const triggers = originFocus.current
      if (triggers.size >= 20) {
        const oldest = triggers.keys().next()
        if (!oldest.done) triggers.delete(oldest.value)
      }
      triggers.set(currentEntry.position, document.activeElement)
    }
    const changed = routeHash(next) !== routeHash(current)
    const nextEntry: WorkflowHistory = { position: currentEntry.position + Number(changed && !replace), origin }
    if (viewChanged || current.query !== next.query) setSearch(next.query)
    if (viewChanged) dirty.current = false
    if (changed && !replace && !window.history.state?.oaradar) {
      window.history.replaceState({ oaradar: currentEntry }, "")
    }
    window.history[changed && !replace ? "pushState" : "replaceState"]({ oaradar: nextEntry }, "", routeHash(next))
    entryRef.current = nextEntry
    setEntry(nextEntry)
    routeRef.current = next
    setRoute(next)
    setMobileNav(false)
    setError("")
  }, [])

  useEffect(() => {
    if (search === query) return
    const currentView = view
    const timer = window.setTimeout(() => {
      if (routeRef.current.view === currentView && routeRef.current.query === query) changeRoute({ query: search, page: 1, selected: null }, true)
    }, 350)
    return () => window.clearTimeout(timer)
  }, [view, search, query, changeRoute])

  const navigate = useCallback((next: View, nextFilter = "", item: number | string | null = null) => {
    changeRoute({ view: next, query: "", filter: nextFilter, page: 1, selected: item })
  }, [changeRoute])

  useEffect(() => {
    const update = () => {
      const next = readRoute()
      const nextEntry = readWorkflowHistory()
      if (dirty.current && next.view !== routeRef.current.view && !window.confirm("设置尚未保存，是否离开？")) {
        const distance = entryRef.current.position - nextEntry.position
        if (distance && window.history.state?.oaradar) {
          window.history.go(distance)
        } else {
          const resetEntry = { position: 0 }
          window.history.pushState({ oaradar: resetEntry }, "", routeHash(routeRef.current))
          entryRef.current = resetEntry
          setEntry(resetEntry)
        }
        return
      }
      if (next.view !== routeRef.current.view) {
        dirty.current = false
        restoringFocus.current = entryRef.current.origin?.position === nextEntry.position
      }
      entryRef.current = nextEntry
      setEntry(nextEntry)
      routeRef.current = next
      setRoute(next)
      setSearch(next.query)
      setMobileNav(false)
      setError("")
    }
    window.addEventListener("popstate", update)
    return () => window.removeEventListener("popstate", update)
  }, [])

  useEffect(() => {
    const abort = new AbortController()
    void api<{ required: boolean; authenticated: boolean }>("/api/auth/status", abort.signal)
      .then(result => { if (!abort.signal.aborted) setAuth(!result.required || result.authenticated) })
      .catch(reason => { if (!abort.signal.aborted) setError(reason instanceof Error ? reason.message : String(reason)) })
    return () => abort.abort()
  }, [])

  const load = useCallback(async () => {
    const matchesRoute = () => {
      const current = routeRef.current
      return requestView(current.view) === dataView && current.page === page && current.query === query && current.filter === filter
    }
    if (!auth || !matchesRoute()) return
    const serial = ++requestSerial.current
    controller.current?.abort()
    const abort = new AbortController(); controller.current = abort
    if (["collection", "screening", "search"].includes(dataView)) {
      setLoadedRoute(requestKey)
      setLoading(false)
      return
    }
    setLoading(true)
    try {
      const params = new URLSearchParams({ page: String(page), page_size: "50" })
      if (query) params.set("query", query)
      if (filter) {
        if (dataView === "markdown" && filter.startsWith("category:")) params.set("category", filter.slice(9))
        else params.set(dataView === "done" ? filter === "no_attachment" ? "attachment_review" : "simple_status" : dataView === "pending" ? "filter" : "status", filter)
      }
      const path = dataView === "overview" ? "/api/simple-status" : dataView === "settings" ? "/api/settings" : `/api/${dataView === "done" ? "done-archives" : dataView === "pending" ? "pending-notifications" : "markdown-outputs"}?${params}`
      const result = await api<Record<string, unknown>>(path, abort.signal)
      if (abort.signal.aborted || serial !== requestSerial.current || !matchesRoute()) return
      if (dataView === "overview") setSimpleStatus(result as unknown as SimpleStatusResponse)
      else if (dataView === "settings") setSettings(result as unknown as SettingsData)
      else {
        if (!Array.isArray(result.items)) throw new Error(dataView === "markdown" ? "Markdown 页面需要 V2 Web API；请重启 oaradar-web 服务后重试" : "页面需要 V2 Web API；请重启 oaradar-web 服务后重试")
        const count = Number(dataView === "markdown" ? result.item_total : result.total) || 0
        setTotal(count)
        if (page > Math.max(1, Math.ceil(count / 50))) { changeRoute({ page: Math.max(1, Math.ceil(count / 50)) }, true); return }
        if (dataView === "done") { setDone(result.items as SimpleDoneItem[]); setDoneMetrics(result.metrics as SimpleDonePage["metrics"]) }
        else if (dataView === "pending") setPending(result.items as PendingRow[])
        else setMarkdown(result.items as MarkdownItem[])
      }
      setLoadedRoute(requestKey)
      failures.current = 0
      setError("")
    } catch (reason) {
      if (!abort.signal.aborted && serial === requestSerial.current && matchesRoute()) { failures.current++; setError(reason instanceof Error ? reason.message : "读取失败") }
    } finally { if (serial === requestSerial.current) setLoading(false) }
  }, [auth, dataView, page, query, filter, requestKey, changeRoute])

  useEffect(() => { void load(); return () => controller.current?.abort() }, [load])

  const activePollRef = useRef(false)
  activePollRef.current = view === "overview" || view === "tasks"
    ? [simpleStatus?.archive.status, simpleStatus?.markdown.status, simpleStatus?.pending.status].includes("working")
    : view === "done"
    ? done.some(row => row.pipeline_status === "processing" || row.delivery?.status === "working")
    : view === "markdown"
    ? markdown.some(row => row.delivery.status === "working")
    : pending.some(row => ["queued", "running"].includes(row.summary_status) || ["sending", "queued", "retrying"].includes(row.feishu_status))

  useEffect(() => {
    if (!auth || ["collection", "screening", "search", "settings"].includes(view)) return
    let live = true
    let timer: number | undefined
    const schedule = () => {
      if (!live) return
      timer = window.setTimeout(() => {
        if (!live) return
        if (!document.hidden && !loadingRef.current) {
          void load().finally(() => { if (live) schedule() })
        } else {
          schedule()
        }
      }, pollDelay(activePollRef.current, failures.current))
    }
    const onVisibility = () => {
      if (!document.hidden && live && !loadingRef.current) void load()
    }
    schedule()
    document.addEventListener("visibilitychange", onVisibility)
    return () => {
      live = false
      if (timer !== undefined) window.clearTimeout(timer)
      document.removeEventListener("visibilitychange", onVisibility)
    }
  }, [auth, view, load])

  const login = async (event: React.FormEvent) => {
    event.preventDefault(); setLoading(true); setError("")
    try { await postApi("/api/auth/login", { token }); setToken(""); setAuth(true) }
    catch (reason) { setError(reason instanceof Error ? reason.message : "登录失败") }
    finally { setLoading(false) }
  }
  const setPage = (value: number) => changeRoute({ page: value })
  const setQuery = (value: string) => setSearch(value)
  const setFilter = (value: string) => changeRoute({ filter: value, page: 1, selected: null })
  const onSelect = (id: number | null) => changeRoute({ selected: id })
  if (auth === false) return <main className="login-page"><form onSubmit={event => void login(event)}><h1>OARadar 本地登录</h1><p>输入本机服务提供的访问令牌。</p><label>访问令牌<input type="password" value={token} onChange={event => setToken(event.target.value)} autoComplete="off" required/></label><button type="submit" disabled={loading}>登录</button>{error && <p role="alert">{error}</p>}</form></main>
  return <div className="app-shell">
    {mobileNav && <button type="button" className="mobile-nav-scrim" aria-label="关闭导航" onClick={() => setMobileNav(false)}/>}
    <aside id="primary-sidebar" className={`sidebar ${mobileNav ? "sidebar-open" : ""}`}>
      <button type="button" className="icon-button mobile-nav-close" title="关闭导航" onClick={() => setMobileNav(false)}><X size={18}/></button>
      <div className="brand"><span className="brand-mark">OA</span><div><strong>OARadar</strong><small>本地知识工作台</small></div></div>
      <nav aria-label="一级导航">
        {CORE_VIEWS.map(id => {
          const item = NAV.find(candidate => candidate.id === id)
          if (!item) return null
          return <button type="button" key={id} aria-current={view === id ? "page" : undefined} className={`nav-item ${view === id ? "nav-active" : ""}`} onClick={() => changeRoute({ view: id, query: "", filter: "", page: 1, selected: null }, false, true)}><item.icon size={18}/><span>{item.label}</span></button>
        })}
        <details className="secondary-navigation" open={!CORE_VIEWS.includes(view)}>
          <summary>更多工具</summary>
          {NAV.filter(item => !CORE_VIEWS.includes(item.id)).map(item => <button type="button" key={item.id} aria-current={view === item.id ? "page" : undefined} className={`nav-item ${view === item.id ? "nav-active" : ""}`} onClick={() => changeRoute({ view: item.id, query: "", filter: "", page: 1, selected: null }, false, true)}><item.icon size={16}/><span>{item.label}</span></button>)}
        </details>
      </nav>
      <div className="privacy"><ShieldCheck size={16}/><span>只读连接<br/><small>原件保存在本机</small></span></div>
    </aside>
    <main className="workspace workflow-page" inert={mobileNav || undefined}>
      <header className="topbar">
        <button type="button" className="icon-button menu-button" title="打开导航" aria-controls="primary-sidebar" aria-expanded={mobileNav} onClick={() => setMobileNav(!mobileNav)}><Menu size={19}/></button>
        <div><h1 ref={heading} tabIndex={-1}>{NAV.find(item => item.id === view)?.label}</h1><p>{NAV.find(item => item.id === view)?.description}</p></div>
        {!managesOwnData && <button type="button" className="icon-button refresh" title="刷新当前页面" onClick={() => void load()} disabled={loading}><RefreshCw size={18} className={loading ? "spin" : ""}/></button>}
      </header>
      {returnToOrigin && <div className="workflow-return"><button type="button" className="simple-link" onClick={returnToOrigin}><ArrowLeft size={16}/>{returnLabel}</button></div>}
      {error && <div className="error-banner" role="alert"><CircleAlert size={18}/><span>{error}</span><button type="button" title="关闭" onClick={() => setError("")}><X size={17}/></button></div>}
      {auth === null && <p>正在验证本地会话…</p>}
      {auth && !managesOwnData && !ready && !error && <p><output>正在读取 OA 同步数据，请稍候…</output></p>}
      {auth && (view === "search" || searchVisited) && <div hidden={view !== "search"}><KnowledgeSearchView onOpenItem={id => navigate("markdown", "", id)}/></div>}
      {auth && sameView && <>
        {(view === "overview" || view === "tasks") && simpleStatus && <SimpleOverviewView data={simpleStatus} onJump={navigate} monitor={view === "tasks"}/>}
        {view === "tasks" && <TaskHistory/>}
        {view === "collection" && <>
          <nav className="workflow-steps" aria-label="采集相关环节">
            <button type="button" onClick={() => navigate("screening")}>检查附件筛选</button>
            <button type="button" onClick={() => navigate("done")}>查看已办原件</button>
            <button type="button" onClick={() => navigate("markdown")}>进入文档处理</button>
            <button type="button" onClick={() => navigate("tasks")}>查看运行记录</button>
          </nav>
          <DoneCollectionPanel refresh={load} initiallyExpanded/>
        </>}
        {view === "screening" && <TitleScreeningPanel refresh={load} onSelect={id => navigate("done", "", id)} onSettings={() => navigate("settings")} initiallyExpanded/>}
        {view === "pending" && <PendingView resultsPending={!ready} rows={ready ? pending : []} total={ready ? total : 0} page={page} pageSize={50} setPage={setPage} query={search} setQuery={setQuery} filter={filter} setFilter={setFilter} selectedId={selected} onSelect={onSelect} refresh={load}/>}
        {view === "done" && <SimpleDoneView resultsPending={!ready} rows={ready ? done : []} total={ready ? total : 0} metrics={doneMetrics} page={page} setPage={setPage} query={search} setQuery={setQuery} filter={filter as SimpleDoneFilter | ""} setFilter={setFilter} selectedId={selected} onSelect={onSelect} refresh={load} onCollection={() => navigate("collection")} onScreening={() => navigate("screening")} onReturn={returnToOrigin} returnLabel={returnLabel} onMarkdown={id => navigate("markdown", "", id)}/>}
        {view === "markdown" && <MarkdownView resultsPending={!ready} rows={ready ? markdown : []} total={ready ? total : 0} currentResults={ready && search === query} page={page} setPage={setPage} query={search} setQuery={setQuery} filter={filter} setFilter={setFilter} selectedId={selected} onSelect={onSelect} refresh={load} onReturn={returnToOrigin} returnLabel={returnLabel} onArchive={id => navigate("done", "", id)} onSearch={() => navigate("search")}/>}
        {view === "settings" && settings && <SimpleSettingsView initial={settings} onDirtyChange={onDirtyChange}/>}
      </>}
    </main>
  </div>
}
export default App
