# OARadar

[English](README.md) | [简体中文](README.zh-CN.md)

OARadar is a local-first, read-only OA workbench with three stable automations: Pending notifications, permanent Done archives, and Source Markdown delivery. It never writes the llm_wiki `wiki/` directory.

The repository contains only application code and synthetic fixtures. OA addresses, credentials, records, attachments, browser state, databases, logs, and generated content are excluded from the repository. Originals and the library remain local; configured Feishu notifications and an explicitly authorized Pending proxy receive the necessary message content.

## Safety model

- OA access is read-only. The application does not approve, reply to, delete, forward, or alter OA records.
- Runtime state is written below the configured `data_root`, which defaults to the ignored local directory `./data`.
- Credentials are not accepted as YAML fields. Use local environment variables or the browser's local credential mechanism.
- Browser profiles, cookies, snapshots, downloads, databases, logs, and local configuration are excluded from Git.
- Container trees are traversed through depth 10. If more children exist, the item is queued as `depth_limit_reached` and is not reported complete.
- Tests use synthetic or irreversibly redacted fixtures only.
- Model processing defaults to loopback Ollama `qwen3.5:9b`. Pending summaries alone may use an explicitly enabled, operator-authorized `pending_proxy`. Its key comes from a local environment variable. Parsing and source classification never select this proxy.

See [docs/security.md](docs/security.md) for the complete public repository boundary.

## Requirements

- Python 3.12 or later
- [uv](https://docs.astral.sh/uv/)
- Node.js 20 or later for the Web UI
- Google Chrome or another supported Chromium executable for collection
- Optional: Docker and a local GPU for MinerU

## Install

```bash
uv sync --extra dev
cp config.example.yaml config.yaml
```

Edit the ignored `config.yaml` and supply the URL and paths for your own OA installation. The values shipped in `config.example.yaml` use the reserved `.invalid` domain and cannot contact a real OA service.

Initialize local storage and inspect the configuration:

```bash
uv run oa init --config config.yaml
uv run oa doctor --config config.yaml
uv run oa status --config config.yaml
```

Convert the archive incrementally and inspect the export ledger:

```bash
uv run oa convert --config config.yaml
uv run oa convert --config config.yaml --item done:12345
uv run oa convert --config config.yaml --force
uv run oa rebuild-markdown --config config.yaml
uv run oa markdown-status --config config.yaml
```

Originals live under `data_root/originals/`; state and parse caches use separate runtime roots. Markdown uses the configured `workspace_root/source_markdown_dir`. An active source-library plan organizes items into company, group, external, publication/study, and unconfirmed folders; otherwise it mirrors the original tree. Each attachment retains its extension and appends `.md`; images use a sibling `.assets` directory. See [the llm_wiki and Obsidian integration guide](docs/llm-wiki-obsidian-integration.md).

Start the loopback-only Web console:

```bash
uv run oa web --config config.yaml
```

The primary navigation is Overview / Pending Notifications / Done Archives / Markdown Output / Settings. Pending data is short-lived: after confirmed Feishu delivery, its business payload is cleaned and only de-duplication facts remain. Done Archive proves original files locally; Markdown Delivery then independently creates ParseArtifact-backed Source Markdown ; item indexes are optional when the active plan sets `delivery.attachments_only`. Curated, legacy review and backfill mainly remain for compatibility. Online attachment verification, screening and classification rules still have active console entry points.

For browser login and read-only discovery, use the relevant `oa login`, `oa batch`, or `oa manifest` commands shown by `uv run oa --help`. Review the planned batch locally before any collection run.

## Archive by initiation time

Without a source-library plan, Done-item raw files and their Markdown mirrors are organized by the OA initiation timestamp as
`raw/done/YYYY/MM/<item>`. The audit page exposes progress and controls for historical path
reconciliation. Items for which OA truly provides no initiation timestamp are placed under
`raw/done/unknown/`; completion and collection timestamps are never substituted. Reconciliation
only moves local artifacts and updates indexes—it does not mutate OA records or reconvert successful
Markdown content.

## Local document processing

The default configuration uses local processing and disables LLM enrichment. When enabled, text enrichment uses only the installed local `qwen3.5:9b`. A loopback MinerU service can be started with:

```bash
docker compose -f mineru/docker-compose.yaml up -d --build mineru-api
```

Pending summaries prefer an explicitly enabled `pending_proxy`, then enabled local Ollama, with deterministic fallback when disabled or attempts are exhausted. The proxy uses Chat Completions and `auto` or `auto:fast`; see `config.example.yaml`. Keep `PENDING_PROXY_API_KEY` in the ignored local `.env`. Only Pending evidence is authorized; browser state and credentials are never sent. New attachment Markdown is published only from an active, valid ParseArtifact; it is never reparsed from the original during publishing.

## Development

Run the Python tests:

```bash
uv run pytest
```

Build the Web UI:

```bash
cd webui
npm ci
npm run check
npm run build
```

Check the exact Git candidate set for sensitive or local-only material:

```bash
uv run python scripts/check_public_release.py
```

The same checks run in GitHub Actions. A finding must be removed or replaced with a clearly synthetic fixture; do not suppress real environment values.

## Important limitations

OA products and deployments differ. The included selectors and adapters may require local configuration or code adaptation. Test with a small, explicitly reviewed sample before scaling collection. OARadar is not a backup of the OA service and does not guarantee regulatory or records-management compliance.

## License

MIT License. See [LICENSE](LICENSE).

## Local OA connection

Copy `.env.example` to `.env` and set `OA_BASE_URL` to the HTTP(S) origin. Adjust the optional application paths if needed. `.env` is ignored by Git; the example contains reserved values only. Save login credentials through the collapsed Login section of the local console. Every inventory synchronization reads the current OA total dynamically.

## Delivery, recovery and incremental upgrades

Archive verification and Markdown delivery are separate facts. Complete delivery requires successful attachment outputs, acceptable source classification, and a verified archive or confirmed absence of attachments. An item index is required only outside `attachments_only` mode. Attachment-only mode creates no empty folder for an item without attachments. Source classification can reorganize Markdown derivatives; originals remain in place.

The application supports hourly incremental, nightly full and daily Done schedules. Actual enablement and execution times depend on local configuration and running services; daily Done defaults to 02:00 local time. Item details show the blocked stage and recovery guidance. Settings consolidate desktop and systemd service observations, including unknown or stale heartbeats.

Failed daily inventory scans retry up to three times that day, after 5, 10 and 20 minutes. Recovery retains the original job and delivery baseline; downloads start only after a complete inventory check. Manual pauses remain paused, and exhausting retries does not block the next day's schedule.
While a desktop inventory or download job holds a live reservation, the ordinary operation worker yields between tasks so audits and realtime capture cannot starve the daily run. The separate local delivery worker continues converting queued files.
Daily new-item receipts can use the existing local KenRadar Feishu channel configured in private `runtime_root/daily-report-settings.json`. After download and delivery tasks settle, the receipt reports discovered, downloaded, fully converted and classified item counts, attachment counts, exclusions and unfinished work. No OA titles, bodies or attachments are sent. Durable receipts survive day boundaries; shared locking prevents concurrent sends and ambiguous outcomes are not blindly retried.

An idle local delivery worker checks historical classifications once per minute, evaluating at most 25 changed items per pass. Changes to `CLASSIFIER_REVISION`, the plan, item metadata or that item's parse evidence invalidate its checkpoint. Only clear improvements enqueue local classification delivery. Manual decisions remain protected; conflicting resolved sources are counted rather than replaced. Originals are neither downloaded nor reparsed. Settings show batch and cumulative improvement/conflict counts; these are change statistics, not verified accuracy. Bump `CLASSIFIER_REVISION` whenever changing the algorithm and restart the local delivery worker.

Search is debounced by 350 ms. Main-list polling adapts between 5 and 15 seconds, backs off to 60 seconds on failures, and pauses while the page is hidden. Restart relevant services after code or configuration changes.
