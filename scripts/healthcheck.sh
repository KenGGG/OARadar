#!/usr/bin/env bash
#
# OARadar operational health check (plan-0805-02 §5.4).
#
# Verifies the systemd units are running, the scheduled runs recorded
# success, the database is readable, the Markdown queue is not backlogged,
# Feishu is configured, and there is disk headroom. OA login validity is
# inferred from the recency of the last successful hourly run (a stale run
# means the saved browser session has likely expired) rather than performing
# a live OA request.
#
# Exit code is non-zero only when a required check fails; WARN lines are
# informational.

set -uo pipefail

CONFIG="${OA_CONFIG:-config.yaml}"
if [[ ! -f "$CONFIG" ]]; then
  echo "config not found: $CONFIG (set OA_CONFIG or run from the project root)" >&2
  exit 2
fi

SYSTEMD=(systemctl --user)
PASS=0
WARN=0
FAIL=0

emit() {  # level name detail
  local level="$1" name="$2" detail="$3"
  printf '%-5s %-22s %s\n' "$level" "$name" "$detail"
  case "$level" in
    OK) PASS=$((PASS+1)) ;;
    WARN) WARN=$((WARN+1)) ;;
    FAIL) FAIL=$((FAIL+1)) ;;
  esac
}

# --- systemd units ---------------------------------------------------------
if "${SYSTEMD[@]}" is-active --quiet oaradar-supervisor.service 2>/dev/null; then
  emit OK "oaradar-supervisor" "active"
else
  emit FAIL "oaradar-supervisor" "not active"
fi

# --- scheduled run records ------------------------------------------------
runs_json="$(uv run oa schedule status --limit 5 --config "$CONFIG" 2>/dev/null || true)"
if [[ -n "$runs_json" ]]; then
  hourly_status="$(printf '%s' "$runs_json" | python3 -c 'import sys,json
try:
    rows=json.load(sys.stdin)
except Exception:
    rows=[]
for r in rows:
    if r.get("stage")=="scheduled_hourly":
        print(r.get("status")); break' 2>/dev/null || true)"
  nightly_status="$(printf '%s' "$runs_json" | python3 -c 'import sys,json
try:
    rows=json.load(sys.stdin)
except Exception:
    rows=[]
for r in rows:
    if r.get("stage")=="scheduled_nightly":
        print(r.get("status")); break' 2>/dev/null || true)"
  if [[ "$hourly_status" == "completed" ]]; then emit OK "hourly-run" "last completed"; else emit WARN "hourly-run" "last=$hourly_status"; fi
  if [[ "$nightly_status" == "completed" ]]; then emit OK "nightly-run" "last completed"; else emit WARN "nightly-run" "last=$nightly_status"; fi
else
  emit WARN "scheduled-runs" "could not read runs table"
fi

# --- database readable -----------------------------------------------------
if uv run oa status --config "$CONFIG" >/dev/null 2>&1; then
  emit OK "database" "readable"
else
  emit FAIL "database" "not readable"
fi

# --- OA login inferred from last hourly run recency -----------------------
if [[ -n "$runs_json" ]]; then
  age_hours="$(printf '%s' "$runs_json" | uv run python -c 'import sys,json
from oa_knowledge.ops.health import last_completed_hourly_age
try:
    rows=json.load(sys.stdin)
except Exception:
    rows=[]
age = last_completed_hourly_age(rows)
if age is not None:
    print(age)' 2>/dev/null || true)"
  if [[ -n "$age_hours" ]]; then
    display_age="$(awk -v age="$age_hours" 'BEGIN {printf "%.1f", age}')"
    if awk -v age="$age_hours" 'BEGIN{exit !(age < 12)}'; then emit OK "oa-login" "last completed hourly ${display_age}h ago"; else emit WARN "oa-login" "last completed hourly ${display_age}h ago — session may have expired"; fi
  else
    emit WARN "oa-login" "no recent hourly run to infer login state"
  fi
else
  emit WARN "oa-login" "could not infer login state"
fi

# --- Markdown queue backlog -------------------------------------------------
if counts="$(uv run python - "$CONFIG" <<'PY'
import sqlite3
import sys
from pathlib import Path
from oa_knowledge.config import load_settings

path = load_settings(Path(sys.argv[1])).database_path.resolve()
with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
    counts = dict(db.execute(
        "SELECT status, COUNT(*) FROM pipeline_tasks WHERE queue_name=? GROUP BY status",
        ("markdown_delivery",),
    ))
print(sum(counts.get(status, 0) for status in ("queued", "local_queued")), counts.get("failed", 0))
PY
)"; then
  read -r pending failed <<<"$counts"
  if (( pending >= 200 || failed > 0 )); then
    emit WARN "markdown-queue" "pending=$pending failed=$failed"
  else
    emit OK "markdown-queue" "pending=$pending failed=$failed"
  fi
else
  emit WARN "markdown-queue" "could not read local delivery queue"
fi

# --- Feishu configuration ---------------------------------------------------
feishu_state="$(uv run oa notifications status --config "$CONFIG" 2>/dev/null | python3 -c 'import sys,json
try: print(json.load(sys.stdin).get("feishu_state"))
except Exception: print("")' 2>/dev/null || true)"
case "$feishu_state" in
  ready) emit OK "feishu" "ready" ;;
  disabled) emit OK "feishu" "disabled (notifications off)" ;;
  "") emit WARN "feishu" "could not read state" ;;
  *) emit WARN "feishu" "state=$feishu_state (misconfigured)" ;;
esac

# --- disk space -------------------------------------------------------------
data_root="$(uv run python - "$CONFIG" <<'PY'
import sys
from pathlib import Path
from oa_knowledge.config import load_settings
print(load_settings(Path(sys.argv[1])).data_root)
PY
)"
free_gb="$(df -P "$data_root" 2>/dev/null | awk 'NR==2{print int($4/1024/1024)}' || echo 0)"
if awk "BEGIN{exit !(${free_gb:-0} > 1)}"; then emit OK "disk" "${free_gb}G free on $data_root"; else emit FAIL "disk" "${free_gb}G free on $data_root"; fi

# --- Web 极简状态接口（结构与隐私检查，不硬编码生产计数） ----------------
port="$(uv run python - "$CONFIG" <<'PY'
import sys
from pathlib import Path
from oa_knowledge.config import load_settings
print(load_settings(Path(sys.argv[1])).web.port)
PY
)"
if command -v curl >/dev/null 2>&1; then
  ss_body="$(curl -fsS --max-time 5 "http://127.0.0.1:${port}/api/simple-status" 2>/dev/null || true)"
  if [[ -z "$ss_body" ]]; then
    emit WARN "simple-status" "web API not reachable on :$port (skip)"
  else
    verdict="$(printf '%s' "$ss_body" | python3 -c 'import sys,json
raw = sys.stdin.read()
try:
    d = json.loads(raw)
except Exception:
    print("invalid-json"); sys.exit(0)
for k in ("generated_at","overall_status","done","pending","oa_activity","attention"):
    if k not in d:
        print("missing-key:"+k); sys.exit(0)
h = d.get("done",{}).get("headline","")+d.get("pending",{}).get("headline","")
if not h.strip():
    print("empty-headline"); sys.exit(0)
for bad in ("payload_json","structured_json","webhook","secret"):
    if bad in raw:
        print("leak:"+bad); sys.exit(0)
print("ok")' 2>/dev/null || echo "check-error")"
    case "$verdict" in
      ok) emit OK "simple-status" "keys present, no credential leak" ;;
      *) emit WARN "simple-status" "issue: $verdict" ;;
    esac
  fi
else
  emit WARN "simple-status" "curl unavailable (skip)"
fi

echo "----"
echo "PASS=$PASS WARN=$WARN FAIL=$FAIL"
if [[ "$FAIL" -gt 0 ]]; then exit 1; fi
exit 0
