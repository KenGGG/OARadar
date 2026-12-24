// 极简状态接口（/api/simple-status）与已办资料响应类型（spec §4-§5）。
// 严格按后端聚合口径声明，前端只渲染这些业务字段，不拼接原始技术状态。
// 禁止 any。

export type BusinessTone = "normal" | "working" | "attention" | "fallback_used" | "completed" | "unknown" | "disabled" | "not_run"

export type SimpleDoneState =
  | "waiting_download"
  | "waiting_markdown"
  | "waiting_classification"
  | "completed"
  | "attention"
  | "excluded"

export type SimpleDoneFilter = SimpleDoneState | "no_attachment"

export type AttentionSeverity = "error" | "warning"

export type AttentionJump = "done" | "pending" | "markdown" | "settings"

export interface SimpleDoneSummary {
  status: BusinessTone
  headline: string
  oa_total: number
  archive_complete: number
  waiting_download_items: number
  download_issue_items: number
  excluded: number
  no_attachment: number
  markdown_ready_items: number
  published_items: number
  queued_items: number
  running_items: number
  failed_items: number
  review_items: number
  last_scan_at: string | null
}

export interface SimplePendingSummary {
  status: BusinessTone
  headline: string
  frequency_text: string
  last_scan_at: string | null
  next_scan_at: string | null
  oa_pending_count: number
  model_name: string
  model_success: number
  model_fallback: number
  model_failed: number
  feishu_sent: number
  feishu_failed: number
  feishu_unknown: number
  last_feishu_success_at: string | null
}

export type OaActivityStatus =
  | "logging_in"
  | "disconnected"
  | "working"
  | "authenticated"
  | "unknown"

export interface SimpleOaActivity {
  status: OaActivityStatus
  label: string
  detail: string
  heartbeat_at: string | null
  progress_current: number | null
  progress_total: number | null
}

export interface SimpleAttentionItem {
  detail?: string | null
  label: string
  severity: AttentionSeverity
  jump: AttentionJump
  filter?: string
}

export interface WorkflowSummary {
  daily_sync?: { enabled: boolean; active: boolean; status: string; next_run_at?: string | null; last_scan_at?: string | null; last_error?: string | null; local_tasks_enqueued?: number }
  status: BusinessTone; headline: string; enabled: boolean | null; total: number; eligible: number
  complete: number; pending: number; failed: number; excluded: number
  last_success_at: string | null; last_scan_at: string | null; next_run_at: string | null
  partial?: number; review?: number; expected_files?: number; successful_files?: number; unsupported_files?: number; failed_files?: number
}
export interface SimpleStatusResponse {
  archive: WorkflowSummary
  markdown: WorkflowSummary
  integrity_check?: { checked: number; missing: number; mismatch: number; unindexed: number; missing_assets?: number; source_mismatch?: number; unreadable?: number; checked_at: string } | null
  local_delivery?: {
    live?: boolean; status?: "running" | "waiting" | "stopped" | "blocked" | "paused" | "maintenance" | "migration_required" | "finished" | "unknown"
    source?: string; queued?: number; running?: number; failed?: number; historical_failed?: number
    worker_state?: "running" | "heartbeat_only" | "stale" | "stopped" | "unknown"
    failed_complete?: number; failed_excluded?: number; failed_incomplete?: number; failed_unverified?: number; paused?: number
    waiting_items?: number; member_checkpoints?: number; last_progress_at?: string | null; stall_suspected?: boolean
    current_title?: string | null; current_attachment?: string | null; parser?: string; actual_format?: string
    available: boolean; message?: string; updated_at?: string; stale?: boolean; stage?: string
    scope_done_items?: number; processed?: number; excluded?: number
    complete_new_or_updated?: number; complete_reused?: number; partial?: number
    final_needs_review?: number; failed_or_missing?: number; awaiting_evidence?: number
    not_processed?: number; attachment_markdown?: number; item_indexes?: number
  }
  generated_at: string
  overall_status: BusinessTone
  done: SimpleDoneSummary
  pending: SimplePendingSummary
  oa_activity: SimpleOaActivity
  attention: SimpleAttentionItem[]
}

export interface SimpleDoneItem {
  id: number
  item_id: string
  title: string
  sender: string | null
  initiated_at: string | null
  completed_at: string | null
  completed_at_text?: string | null
  pipeline_status: string
  archive_relpath: string | null
  file_count: number | null
  attachment_names: string[]
  attachment_review_label: string | null
  no_attachment_confirmed?: boolean
  simple_status: SimpleDoneState
  delivery?: { status: string; index_status: string; classification_status: string; expected: number; successful: number; reason: string | null } | null
  simple_status_label: string
  attention_reason: string | null
  updated_at: string | null
}

export interface SimpleDonePage {
  items: SimpleDoneItem[]
  total: number
  page: number
  page_size: number
  metrics: { oa_done_total: number; downloaded_items: number; verified_attachments: number }
  lifecycle_pilot_status: string
}
