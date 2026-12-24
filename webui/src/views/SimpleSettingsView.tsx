import { api, postApi, patchApi, putApi, deleteApi } from "../lib/api"
import { useCallback, useEffect, useRef, useState } from "react"
import {
  Archive, Bell, BookOpen, BrainCircuit, Pencil, Save, Trash2, X,
} from "lucide-react"
import { Field, NumberField, Toggle, SecretState, type SettingsData } from "../components/shared"
import { ArchiveClassificationSettings } from "./ArchiveClassificationSettings"
import { TitleRuleSettings } from "./TitleRuleSettings"
import { ServiceHealthPanel } from "./ServiceHealthPanel"

type TitleExclusionPolicy = { id: number; pattern: string; action: string; scope: string; enabled: boolean; updated_at: string | null }

function editableSettings(value: SettingsData) {
  return JSON.stringify([value.summary_model, value.feishu, value.data_cleanup, value.markdown, value.pending_proxy])
}

export function SimpleSettingsView({ initial, onDirtyChange }: {
  initial: SettingsData; onDirtyChange?: (dirty: boolean) => void
}) {
  const [form, setForm] = useState<SettingsData>(initial)
  function updateProxy(fields: Partial<Pick<NonNullable<SettingsData["pending_proxy"]>, "enabled" | "base_url" | "model">>) {
    setForm(value => value.pending_proxy
      ? { ...value, pending_proxy: { ...value.pending_proxy, ...fields } }
      : value)
  }
  const [saving, setSaving] = useState(false)
  const [message, setMessage] = useState("")
  const [titleKeywords, setTitleKeywords] = useState("")
  const [policies, setPolicies] = useState<TitleExclusionPolicy[]>([])
  const [editingId, setEditingId] = useState<number | null>(null)
  const [editingPattern, setEditingPattern] = useState("")
  const [archiveDirty, setArchiveDirty] = useState(false)
  const [ruleDirty, setRuleDirty] = useState(false)
  const [rulePlanActive, setRulePlanActive] = useState(true)

  const [baseline, setBaseline] = useState(() => editableSettings(initial))
  const [restartRequired, setRestartRequired] = useState(!!initial.restart_required)
  const [policyError, setPolicyError] = useState("")
  const commonDirty = editableSettings(form) !== baseline
  const dirty = archiveDirty || ruleDirty || commonDirty || !!titleKeywords.trim()
    || (editingId !== null && editingPattern !== policies.find(policy => policy.id === editingId)?.pattern)
  const dirtyRef = useRef(dirty)
  dirtyRef.current = dirty
  useEffect(() => {
    if (!dirtyRef.current && !restartRequired) { setForm(initial); setBaseline(editableSettings(initial)) }
  }, [initial, restartRequired])
  useEffect(() => { onDirtyChange?.(dirty) }, [dirty, onDirtyChange])
  useEffect(() => {
    const preventDiscard = (event: BeforeUnloadEvent) => {
      if (!dirtyRef.current) return
      event.preventDefault(); event.returnValue = ""
    }
    window.addEventListener("beforeunload", preventDiscard)
    return () => window.removeEventListener("beforeunload", preventDiscard)
  }, [])
  const loadPolicies = useCallback(async () => {
    const result = await api<TitleExclusionPolicy[]>("/api/policies")
    setPolicies(result.filter(policy => policy.scope === "title"))
    setPolicyError("")
  }, [])
  useEffect(() => {
    void loadPolicies().catch(reason => setPolicyError(`关键词读取失败：${reason instanceof Error ? reason.message : "请重试"}`))
  }, [loadPolicies])

  const saveTitleKeywords = async () => {
    if (!titleKeywords.trim()) return
    setSaving(true); setMessage("")
    try {
      const result = await postApi<{ keyword_count: number; applied_count: number }>("/api/policies/bulk", {
        text: titleKeywords, action: "skip", scope: "title",
      })
      setTitleKeywords("")
      await loadPolicies()
      setMessage(`已保存 ${result.keyword_count} 个标题排除关键词；后续已办同步会在进入详情页前应用。`)
    } catch (reason) { setMessage(reason instanceof Error ? reason.message : "保存失败") }
    finally { setSaving(false) }
  }

  const removeTitleKeyword = async (policy: TitleExclusionPolicy) => {
    setSaving(true); setMessage("")
    try {
      const result = await deleteApi<{ affected_count: number }>(`/api/policies/${policy.id}`)
      await loadPolicies()
      setMessage(`已删除“${policy.pattern}”；已重新判定 ${result.affected_count} 个事项。`)
    } catch (reason) { setMessage(reason instanceof Error ? reason.message : "删除失败") }
    finally { setSaving(false) }
  }

  const startEditingTitleKeyword = (policy: TitleExclusionPolicy) => {
    setEditingId(policy.id)
    setEditingPattern(policy.pattern)
    setMessage("")
  }

  const saveEditedTitleKeyword = async (policy: TitleExclusionPolicy) => {
    if (!editingPattern.trim()) return
    setSaving(true); setMessage("")
    try {
      await putApi(`/api/policies/${policy.id}`, { pattern: editingPattern })
      setEditingId(null); setEditingPattern("")
      await loadPolicies()
      setMessage(`已更新“${policy.pattern}”；后续已办同步会使用新关键词。`)
    } catch (reason) { setMessage(reason instanceof Error ? reason.message : "更新失败") }
    finally { setSaving(false) }
  }

  const save = async () => {
    setSaving(true); setMessage("")
    const payload = {
      ...(form.pending_proxy ? { pending_proxy: { enabled: form.pending_proxy.enabled, base_url: form.pending_proxy.base_url, model: form.pending_proxy.model, api_key_env: form.pending_proxy.api_key_env, timeout_seconds: form.pending_proxy.timeout_seconds, max_tokens: form.pending_proxy.max_tokens, context_window: form.pending_proxy.context_window } } : {}),
      llm: {
        enabled: form.summary_model.enabled, active_provider: form.summary_model.active_provider,
        ollama_base_url: form.summary_model.ollama_base_url, ollama_model: form.summary_model.ollama_model,
        timeout_seconds: Number(form.summary_model.timeout_seconds), max_tokens: Number(form.summary_model.max_tokens),
        temperature: Number(form.summary_model.temperature), max_retries: Number(form.summary_model.max_retries),
        max_concurrency: Number(form.summary_model.max_concurrency),
      },
      feishu: {
        enabled: form.feishu.enabled, message_type: form.feishu.message_type,
        max_items_per_section: Number(form.feishu.max_items_per_section), redact_confidential: form.feishu.redact_confidential,
        retry_attempts: Number(form.feishu.retry_attempts),
      },
      pending_cleanup: { ...form.data_cleanup },
      markdown_export: { ...form.markdown },
    }
    try {
      const result = await patchApi<SettingsData & { restart_required?: boolean }>("/api/settings", payload)
      const saved = result?.summary_model ? result : form
      setForm(saved); setBaseline(editableSettings(saved))
      setRestartRequired(result?.restart_required !== false)
      setMessage(result?.restart_required === false ? "设置已保存并生效。" : "设置已保存到配置文件；当前服务仍使用原配置，需要重启服务后生效。")
    } catch (reason) { setMessage(reason instanceof Error ? reason.message : "保存失败") }
    finally { setSaving(false) }
  }

  const toggle = (group: "summary_model" | "feishu" | "data_cleanup" | "markdown", key: string, value: boolean | string | number) =>
    setForm(f => ({ ...f, [group]: { ...(f[group] as Record<string, unknown>), [key]: value } }))

  return <section className="settings-stack settings-page">
    <header className="settings-page-header">
      <div><h2>系统设置</h2><p>调整本地处理与通知设置；下载筛选规则在下方预演并单独保存。</p></div>
      <button type="button" className="button-primary" onClick={() => void save()} disabled={saving || !commonDirty}><Save size={16}/>{saving ? "保存中" : "保存通用设置"}</button>
    </header>
    {message && <output className="settings-message settings-page-message">{message}</output>}

    {dirty && <p className="settings-help"><output>有未保存的修改。</output></p>}
    {restartRequired && <p className="notice">配置已保存，等待重启服务后生效。</p>}
    <nav className="settings-jump" aria-label="设置分区">
      {[["settings-notifications", "通知与摘要"], ["settings-archive", "筛选与分类"], ["settings-markdown", "输出设置"], ["settings-runtime", "后台服务"]].map(([id, label]) => <button type="button" key={id} onClick={() => document.getElementById(id)?.scrollIntoView({ behavior: "smooth", block: "start" })}>{label}</button>)}
    </nav>
    <div className="settings-effective">当前待办摘要：<strong>{form.pending_proxy?.enabled ? `专用代理 · ${form.pending_proxy.model}` : form.summary_model.enabled ? `本地模型 · ${form.summary_model.ollama_model}` : "规则摘要"}</strong>{dirty && <span>（包含未保存修改）</span>}</div>
    <fieldset className="settings-layout" disabled={saving} style={{ border: 0, padding: 0, margin: 0, minWidth: 0 }}>
    <div id="settings-notifications" className="settings-panel settings-panel-monitor"><header className="settings-panel-header"><span><Bell size={18}/></span><div><h2>待办摘要与飞书</h2><p>控制摘要生成与通知；飞书开关不影响待办扫描。</p></div></header>
      <div className="settings-sub settings-sub-card"><h3>摘要与通知开关</h3>
        <Toggle label="启用飞书通知" checked={form.feishu.enabled} change={v => toggle("feishu", "enabled", v)}/>
        <Toggle label="启用本地模型摘要" checked={form.summary_model.enabled} change={v => toggle("summary_model", "enabled", v)}/>
      </div>
      <div className="settings-sub settings-sub-card"><h3>摘要模型</h3>
        {form.pending_proxy && <details className="provider-config"><summary>配置待办代理</summary><div className="settings-sub-card"><h3>待办专用代理</h3><p>启用后优先发送待办证据到此代理；失败重试耗尽后使用规则兜底。附件解析和来源分类保持本地处理。</p>
          <Toggle label="授权使用待办代理" checked={form.pending_proxy.enabled} change={enabled => updateProxy({ enabled })}/>
          <Field label="代理 API 地址" value={form.pending_proxy.base_url} change={base_url => updateProxy({ base_url })}/>
          <Field label="代理模型" value={form.pending_proxy.model} change={model => updateProxy({ model })}/>
          <SecretState label="代理密钥（本机环境变量）" configured={!!form.pending_proxy.api_key_configured}/>
        </div></details>}
        <details className="provider-config"><summary>本地模型连接与参数</summary>
        <div className="field-pair">
          <Field label="API 地址" value={form.summary_model.ollama_base_url} change={v => toggle("summary_model", "ollama_base_url", v)}/>
          <Field label="模型" value={form.summary_model.ollama_model} change={v => toggle("summary_model", "ollama_model", v)}/>
        </div>
        <details className="settings-advanced"><summary>高级参数</summary><div className="field-pair field-pair-4">
          <NumberField label="超时（秒）" value={form.summary_model.timeout_seconds} change={v => toggle("summary_model", "timeout_seconds", v)}/>
          <NumberField label="最大输出" value={form.summary_model.max_tokens} change={v => toggle("summary_model", "max_tokens", v)}/>
          <NumberField label="温度" value={form.summary_model.temperature} step="0.1" change={v => toggle("summary_model", "temperature", v)}/>
          <NumberField label="最大并发" value={form.summary_model.max_concurrency} change={v => toggle("summary_model", "max_concurrency", v)}/>
        </div></details>
        </details>
        <SecretState label={form.feishu.webhook_env || "FEISHU_WEBHOOK"} configured={!!form.feishu.webhook_configured}/>
        <SecretState label={form.feishu.secret_env || "FEISHU_SECRET"} configured={!!form.feishu.secret_configured}/>
      </div>
      <div className="settings-sub settings-sub-card"><h3>飞书通知</h3>
        <div className="field-pair">
          <NumberField label="单次最大事项数" value={form.feishu.max_items_per_section} change={v => toggle("feishu", "max_items_per_section", v)}/>
          <details className="settings-advanced"><summary>高级参数</summary><NumberField label="重试次数" value={form.feishu.retry_attempts} change={v => toggle("feishu", "retry_attempts", v)}/></details>
        </div>
        <Toggle label="通知内容脱敏" checked={form.feishu.redact_confidential} change={v => toggle("feishu", "redact_confidential", v)}/>
      </div>
      <div className="settings-sub settings-sub-card"><h3>数据清理</h3>
        <Toggle label="飞书成功后自动清理" checked={form.data_cleanup.auto_cleanup_after_success} change={v => toggle("data_cleanup", "auto_cleanup_after_success", v)}/>
        <div className="field-pair">
          <NumberField label="清理延迟（小时）" value={form.data_cleanup.cleanup_delay_hours} change={v => toggle("data_cleanup", "cleanup_delay_hours", v)}/>
          <NumberField label="失败数据保留天数" value={form.data_cleanup.failed_retention_days} change={v => toggle("data_cleanup", "failed_retention_days", v)}/>
        </div>
        <details className="provider-config"><summary>内容保留选项</summary>
        <Toggle label="保留摘要正文" checked={form.data_cleanup.keep_summary_body} change={v => toggle("data_cleanup", "keep_summary_body", v)}/>
        <Toggle label="保留页面快照" checked={form.data_cleanup.keep_page_snapshot} change={v => toggle("data_cleanup", "keep_page_snapshot", v)}/>
        <Toggle label="保留临时附件" checked={form.data_cleanup.keep_temp_attachments} change={v => toggle("data_cleanup", "keep_temp_attachments", v)}/>
        </details>
      </div>
    </div>

    <div id="settings-archive" className="settings-panel settings-panel-archive"><header className="settings-panel-header"><span><Archive size={18}/></span><div><h2>已办归档</h2><p>附件保留规则与标题排除关键词。</p></div></header>
      <div className="detail-grid settings-status-grid">
        <div className="info"><span>已办监控</span><strong>{initial.done_archive.enabled ? "已启用" : "未启用"}</strong></div>
        <div className="info"><span>永久归档根目录</span><strong>{initial.done_archive.archive_dir}</strong></div>
        <div className="info"><span>计算 SHA256</span><strong>{initial.done_archive.compute_sha256 ? "是" : "否"}</strong></div>
        <div className="info"><span>压缩包展开深度</span><strong>{String(initial.done_archive.max_attachment_depth)}</strong></div>
      </div>
      <TitleRuleSettings onDirtyChange={setRuleDirty} onActive={setRulePlanActive}/>
      <ArchiveClassificationSettings onDirtyChange={setArchiveDirty}/>
      {!rulePlanActive && <div className="settings-sub settings-sub-card policy-manager"><h3>标题排除关键词</h3>
        <p className="settings-help">命中关键词的已办事项不会进入详情页，也不会下载附件。每行一个关键词。</p>
        <textarea className="settings-textarea" value={titleKeywords} onChange={e => setTitleKeywords(e.target.value)} placeholder="例如：会议通知" />
        <div className="policy-actions"><button type="button" className="button-primary" onClick={() => void saveTitleKeywords()} disabled={saving || !titleKeywords.trim()}><Save size={16}/>保存关键词</button></div>
        {policyError && <div className="error-banner" role="alert">{policyError}<button type="button" onClick={() => void loadPolicies().catch(reason => setPolicyError(`关键词读取失败：${reason instanceof Error ? reason.message : "请重试"}`))}>重新读取</button></div>}
        <div className="policy-list">
          {policies.map(policy => <div className="policy-row" key={policy.id}>
            {editingId === policy.id ? <input className="policy-edit-input" value={editingPattern} onChange={e => setEditingPattern(e.target.value)} aria-label="编辑标题排除关键词" /> : <span>{policy.pattern}</span>}
            <div className="policy-row-actions">
              {editingId === policy.id ? <><button type="button" className="icon-button policy-save" title="保存修改" onClick={() => void saveEditedTitleKeyword(policy)} disabled={saving || !editingPattern.trim()}><Save size={15}/></button><button type="button" className="icon-button" title="取消编辑" onClick={() => { setEditingId(null); setEditingPattern("") }} disabled={saving}><X size={15}/></button></> : <><button type="button" className="icon-button" title={`编辑 ${policy.pattern}`} onClick={() => startEditingTitleKeyword(policy)} disabled={saving}><Pencil size={15}/></button><button type="button" className="icon-button policy-delete" title={`删除 ${policy.pattern}`} onClick={() => void removeTitleKeyword(policy)} disabled={saving}><Trash2 size={15}/></button></>}
            </div>
          </div>)}
          {!policies.length && !policyError && <span className="settings-help">尚未设置标题排除关键词。</span>}
        </div>
      </div>}
    </div>

    <div id="settings-markdown" className="settings-panel"><header className="settings-panel-header"><span><BookOpen size={18}/></span><div><h2>Source Markdown 生成</h2><p>原件转换与发布目录设置。</p></div></header>
      <div className="settings-sub settings-sub-card">
        <Toggle label="启用 Source Markdown 生成" checked={form.markdown.enabled} change={v => toggle("markdown", "enabled", v)}/>
        <details className="provider-config"><summary>输出目录与发布选项</summary>
        <Field label="中间输出目录" value={String(form.markdown.source_markdown_dir ?? "")} change={v => toggle("markdown", "source_markdown_dir", v)}/>
        <Field label="Workspace 根目录" value={String(form.markdown.workspace_root ?? "")} change={v => toggle("markdown", "workspace_root", v)}/>
        <Toggle label="保持来源目录结构" checked={!!form.markdown.preserve_source_tree} change={v => toggle("markdown", "preserve_source_tree", v)}/>
        <Toggle label="写入 YAML frontmatter" checked={!!form.markdown.write_frontmatter} change={v => toggle("markdown", "write_frontmatter", v)}/>
        <Toggle label="原子发布" checked={!!form.markdown.atomic_publish} change={v => toggle("markdown", "atomic_publish", v)}/>
        </details>
      </div>
    </div>

    <details className="settings-panel"><summary className="settings-panel-header"><span><BrainCircuit size={18}/></span><div><h2>输出目录状态</h2><p>按需查看工作区路径与发布能力。</p></div></summary>
      <div className="detail-grid settings-status-grid">
        <div className="info"><span>知识工作区根目录</span><strong>{initial.llm_wiki.workspace_root}</strong></div>
        <div className="info"><span>Source Markdown 目录</span><strong>{initial.llm_wiki.source_dir}</strong></div>
        <div className="info"><span>发布目录存在</span><strong>{initial.llm_wiki.source_dir_exists ? "是" : "否"}</strong></div>
        <div className="info"><span>发布目录可写</span><strong>{initial.llm_wiki.source_dir_writable ? "是" : "否"}</strong></div>
        <div className="info"><span>写入元数据头</span><strong>{initial.llm_wiki.write_frontmatter ? "是" : "否"}</strong></div>
        <div className="info"><span>原子发布</span><strong>{initial.llm_wiki.atomic_publish ? "是" : "否"}</strong></div>
      </div>
    </details>
    </fieldset>

    <div id="settings-runtime"><ServiceHealthPanel/></div>
    {commonDirty && <div className="settings-page-footer">
      <span>通用设置有未保存修改；筛选与分类规则请在对应区域单独保存。</span>
      <button type="button" className="button-primary" onClick={() => void save()} disabled={saving}><Save size={16}/>{saving ? "保存中" : "保存设置"}</button>
    </div>}
  </section>
}
