import type { ReactNode } from "react"

export type PendingDetail = {
  id: number; logical_item_id: number; title: string; sender: string | null; current_node: string | null
  identity: Record<string, boolean>; snapshot: null | { id: number; kind: string; version: number; payload: Record<string, unknown> }
  evidence_files: { id: number; role: string; status: string; local_relpath: string | null }[]
  attachments: { id: number; ordinal: number; role: string; name: string; status: string; error_code: string | null; retry_count: number; size_bytes: number | null; sha256: string | null; local_relpath: string | null; content_reused: boolean; knowledge_document_id: number | null; archive: null | { id: number; format: string; status: string; security_status: string; members: { id: number; path: string; status: string; error_code: string | null }[] } }[]
  lifecycle_pilot_status: string
  ollama_summary: null | { summary: string; matter_type: string; current_stage: string; key_points: string[]; required_action: string; confidence: number }
  ollama_summary_status: string
  cleanup_status: string; cleaned_at: string | null; notify_fingerprint: string | null; allow_renotify: boolean
  occurrence_status: string; feishu_status: string
  can_retry_delivery: boolean; requires_delivery_reconciliation: boolean; can_cleanup: boolean
  oa_gone_at: string | null
  discovery_hash: string | null
  stages: Record<"discovery" | "download" | "markdown" | "summary" | "feishu" | "cleanup", "pending" | "running" | "done" | "failed" | "review">
}

export type SettingsData = {
  pending_proxy?: { enabled: boolean; base_url: string; model: string; api_key_env: string; api_key_configured?: boolean; timeout_seconds: number; max_tokens: number; context_window: number }
  restart_required?: boolean
  pending_monitor: { feishu_enabled: boolean; llm_enabled: boolean }
  summary_model: {
    enabled: boolean; active_provider: string; ollama_base_url: string; ollama_model: string
    timeout_seconds: number; max_tokens: number; temperature: number; max_retries: number; max_concurrency: number
  }
  feishu: {
    enabled: boolean; message_type: string; max_items_per_section: number; redact_confidential: boolean
    retry_attempts: number; webhook_env: string; secret_env: string; webhook_configured?: boolean; secret_configured?: boolean
  }
  data_cleanup: {
    auto_cleanup_after_success: boolean; cleanup_delay_hours: number; failed_retention_days: number
    keep_summary_body: boolean; keep_page_snapshot: boolean; keep_temp_attachments: boolean; allow_force_cleanup: boolean
  }
  done_archive: { enabled: boolean; archive_dir: string; compute_sha256: boolean; max_attachment_depth: number }
  markdown: {
    enabled: boolean; workspace_root: string; source_markdown_dir: string; preserve_source_tree: boolean
    write_frontmatter: boolean; atomic_publish: boolean
  }
  llm_wiki: { workspace_root: string; source_dir: string; source_dir_exists: boolean; source_dir_writable: boolean; write_frontmatter: boolean; atomic_publish: boolean }
}

export type ServiceStatus = {
  installed: boolean; enabled: boolean; active: boolean
  last_started_at: string | null; last_error: string | null; next_run_at: string | null
}

export type ScheduleData = {
  recent_runs: { run_key: string; stage: string; status: string; started_at: string | null; finished_at: string | null; summary: Record<string, unknown> }[]
  last_scan_at: string | null
  overall_status: string
  services: Record<"web" | "worker" | "markdown_worker" | "hourly_timer" | "nightly_timer", ServiceStatus>
  system_info: { git_commit: string | null; build_time: string | null }
  schedule_available: boolean
  hourly_enabled: boolean | null
  next_run_at: string | null
  summary: {
    pending_new: number; pending_changed: number; done_new: number
    markdown_backlog: number
    feishu: { state: string; sent: number; failed: number }
    oa_login: { status: string; checked_at: string | null }
    nightly: {
      last_at: string | null; source_total: number; pages_scanned: number
      new_items: number; changed_items: number; baseline_hashes: number; retry_items: number
      knowledge_tasks_enqueued: number; download_jobs_enqueued: number
    }
  }
  notifications: { feishu_state: string; last_success_at: string | null; last_error_code: string | null; last_error_at: string | null; counts: Record<string, number> }
}

export const time = (value: string | null) => value ? new Date(value).toLocaleString("zh-CN", { hour12: false }) : "-"
export const size = (value: number | null) => value == null ? "-" : value < 1024 * 1024 ? `${(value / 1024).toFixed(1)} KB` : value < 1024 ** 3 ? `${(value / 1024 / 1024).toFixed(1)} MB` : `${(value / 1024 ** 3).toFixed(2)} GB`

export function Badge({ tone = "neutral", children }: { tone?: "good" | "warn" | "bad" | "info" | "neutral"; children: ReactNode }) {
  return <span className={`status status-${tone}`}>{children}</span>
}

export function Field({ label, value, change }: { label: string; value: string; change: (v: string) => void }) {
  return <label className="setting-field"><span>{label}</span><input value={value} onChange={e => change(e.target.value)}/></label>
}

export function NumberField({ label, value, change, step = "1" }: { label: string; value: number; change: (v: number) => void; step?: string }) {
  return <label className="setting-field"><span>{label}</span><input type="number" step={step} value={value} onChange={e => change(Number(e.target.value))}/></label>
}

export function Toggle({ label, checked, change }: { label: string; checked: boolean; change: (v: boolean) => void }) {
  return <label className="setting-toggle"><span>{label}</span><input type="checkbox" checked={checked} onChange={e => change(e.target.checked)}/></label>
}

export function SecretState({ label, configured }: { label: string; configured: boolean }) {
  return <div className="secret-state"><span>{label}</span><Badge tone={configured ? "good" : "warn"}>{configured ? "已配置" : "未配置"}</Badge></div>
}
