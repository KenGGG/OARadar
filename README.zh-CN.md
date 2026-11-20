# OARadar

[English](README.md) | [简体中文](README.zh-CN.md)

OARadar 是本地优先、只读访问 OA 的个人工作台，稳定运行三条自动化：待办通知、已办永久归档与 Source Markdown 交付；不会写入 llm_wiki 的 `wiki/` 目录。

本仓库仅包含应用代码和合成测试夹具。OA 地址、凭据、业务记录、附件、浏览器状态、数据库、日志和生成资料不进入仓库。原件与资料库保存在本机；飞书通知与显式授权的待办代理按配置发送必要内容。

## 安全模型

- OA 访问严格只读；应用不会审批、回复、删除、转发或修改 OA 记录。
- 运行状态写入配置的 `data_root`，默认是已被 Git 忽略的本地目录 `./data`。
- YAML 配置不接受明文凭据；请使用本地环境变量或浏览器的本地凭据机制。
- 浏览器配置文件、Cookie、快照、下载文件、数据库、日志和本地配置均不会进入 Git。
- 容器树最多遍历 10 层；如仍有子节点，将事项加入 `depth_limit_reached` 队列，且不会错误报告为完成。
- 测试只使用合成或不可逆脱敏的夹具。
- 默认模型处理使用回环地址上的 Ollama `qwen3.5:9b`。只有待办摘要可通过显式启用的 `pending_proxy` 发送到操作者授权的 OpenAI 兼容代理；代理会收到摘要证据，密钥仅从本机环境变量读取。解析与来源分类不使用该代理。

完整的公开仓库边界见 [安全文档](docs/security.md)。

## 环境要求

- Python 3.12 或更高版本
- [uv](https://docs.astral.sh/uv/)
- Web UI 需要 Node.js 20 或更高版本
- 采集需要 Google Chrome 或其他受支持的 Chromium 可执行文件
- 可选：用于 MinerU 的 Docker 和本地 GPU

## 安装

```bash
uv sync --extra dev
cp config.example.yaml config.yaml
```

编辑已被 Git 忽略的 `config.yaml`，填写你自己的 OA 地址和路径。`config.example.yaml` 使用保留的 `.invalid` 域名，不会连接真实 OA 系统。

初始化本地存储并检查配置：

```bash
uv run oa init --config config.yaml
uv run oa doctor --config config.yaml
uv run oa status --config config.yaml
```

增量转换归档并检查导出账本：

```bash
uv run oa convert --config config.yaml
uv run oa convert --config config.yaml --item done:12345
uv run oa convert --config config.yaml --force
uv run oa rebuild-markdown --config config.yaml
uv run oa markdown-status --config config.yaml
```

原件保存在配置的 `data_root/originals/`，状态与解析缓存采用独立运行目录。Markdown 写入配置的 `workspace_root/source_markdown_dir`。启用五类来源资料库时，按本公司、集团、外部机构、刊物学习资料、待确认组织事项目录；未启用时使用原件镜像路径。每个附件保留原扩展名并追加 `.md`（例如 `报告.pdf.md`），图片放在同名 `.assets` 目录。详见 [llm_wiki 与 Obsidian 集成指南](docs/llm-wiki-obsidian-integration.md)。

启动仅监听回环地址的 Web 控制台：

```bash
uv run oa web --config config.yaml
```

Web 控制台一级导航固定为「总览 / 待办通知 / 已办资料 / Markdown 输出 / 系统设置」。待办是短生命周期数据：飞书确认成功后清理业务内容，只保留去重事实；已办归档只证明原件完整；Markdown 交付独立从有效 ParseArtifact 发布 Source Markdown，，是否生成事项 `_index.md` 由当前分类方案的 `delivery.attachments_only` 决定。Curated、旧 Review 和 Backfill 主要保留历史兼容；在线附件核验、下载筛选与分类规则仍有当前页面入口。所有 OA 交互严格只读。

判定口径（重要）：

- 原件完整与 Markdown 完整交付分别统计。交付要求附件全部成功、来源状态符合要求、原件核验通过或明确确认无附件；`attachments_only` 模式不要求 `_index.md`，无附件事项不生成空目录。其他模式还要求事项索引成功。分类可调整 Markdown 派生目录，原件保留原位。
- 系统包含每小时增量、夜间全量与每日已办同步机制；实际启用状态、时间及下次运行以本机配置和后台服务状态为准。每日已办默认时间为本地 02:00。
  每日清单同步失败后，当天最多自动重试 3 次，等待时间依次为 5、10、20 分钟；继续使用原任务及交付基线，完整核对清单后才启动下载。手动暂停的任务不会被自动恢复，重试耗尽不影响次日调度。
  桌面清单或下载任务保有有效预约时，普通后台 worker 会在任务之间让出执行机会，避免核验和实时采集持续占用浏览器；独立的本地交付 worker 继续转换文件。
  每日新增事项的下载、转换和分类任务结束后，可通过本机 KenRadar 已配置的飞书通道发送数量汇总（路由保存在私有 `runtime_root/daily-report-settings.json`）。消息列明新增、下载成功、完整 MD 化、分类成功、排除及未完成数量，不发送 OA 标题、正文或附件。跨天等待结果，未知发送结果不自动重发；两个调度入口通过共享锁避免重复投递。
- 模型“确定性兜底”**不等于**“模型成功”：兜底计数单独展示，不计入 qwen 成功数。
- 复杂诊断位于「系统设置 → 高级维护」；OA 正文、附件名与凭据不出现在默认页面。

详见 [极简 WebUI 设计规格](docs/superpowers/specs/2026-08-17-webui-simplification-design.md) 与 [实施计划](docs/superpowers/plans/2026-08-17-webui-simplification-implementation.md)。

如需浏览器登录和只读发现，请使用 `uv run oa --help` 中列出的 `oa login`、`oa batch` 或 `oa manifest` 命令。执行任何采集前，请先在本地审查计划批次。

## 按发起时间归档

未启用来源资料库时，已办归档与 Markdown 镜像按 OA“发起时间”组织为
`raw/done/YYYY/MM/<事项>`。审计页的“发起时间归档校准”可查看并控制历史目录迁移；
若 OA 确实没有发起时间，事项会进入 `raw/done/unknown/`，系统不会用办结时间或采集时间
冒充发起时间。校准仅移动本地文件并更新索引，不会修改 OA 记录，也不会重新转换已成功的
Markdown 内容。

## 本地文档处理

默认配置使用本地处理并关闭 LLM 内容加工。可以通过以下命令启动仅监听回环地址的 MinerU 服务：

```bash
docker compose -f mineru/docker-compose.yaml up -d --build mineru-api
```

待办摘要优先使用显式启用的 `pending_proxy`，否则使用已启用的本地 Ollama；关闭模型或重试耗尽时使用确定性规则兜底。代理使用 `/v1/chat/completions`，模型可设为 `auto` 或 `auto:fast`，配置见 `config.example.yaml`；密钥填入被 Git 忽略的 `.env` 中 `PENDING_PROXY_API_KEY`。代理授权仅覆盖待办证据，不发送浏览器状态或凭据。新附件 Markdown 只允许从 active ParseArtifact 发布，发布时不会重新解析原件。

## 开发

运行 Python 测试：

```bash
uv run pytest
```

构建 Web UI：

```bash
cd webui
npm ci
npm run check
npm run build
```

检查即将纳入 Git 的候选文件中是否包含敏感或仅限本地的内容：

```bash
uv run python scripts/check_public_release.py
```

GitHub Actions 会执行相同检查。如发现问题，必须删除相关内容或替换为明确的合成夹具；不得通过抑制规则隐藏真实环境数据。

## 重要限制

不同 OA 产品和部署方式之间存在差异，仓库内的选择器和适配器可能需要本地配置或代码调整。扩大采集规模前，请先使用少量且经过明确审查的样本进行测试。OARadar 不是 OA 系统的完整备份，也不承诺满足监管或档案管理合规要求。

## 许可证

MIT License，详见 [LICENSE](LICENSE)。

## 本机 OA 连接配置

复制 `.env.example` 为 `.env`，填写 `OA_BASE_URL`（协议、主机和可选端口）。默认路径适用于致远 OA，其他路径可在同一文件调整。`.env` 不会纳入 Git，示例文件只使用保留域名。密码在网页折叠的“登录账号”中保存到 Windows 凭据管理器。已办总数在每次同步时自动读取，后续新增事项可再次更新清单。

## 异常恢复与历史分类优化

事项详情提供当前阶段、阻塞原因与下一步；原件重试走只读采集，Markdown 重试只走本地交付。系统设置的后台服务面板汇总桌面进程与 systemd 服务；缺少心跳显示待确认，不推测为运行正常。

本地交付 Worker 空闲时每分钟检查一次历史分类输入，每批最多评估 25 项。算法 `CLASSIFIER_REVISION`、方案、事项元数据或该事项解析证据改变才重新评估；只把明确减少待确认或补全来源信息的结果加入本地分类交付队列。不重新下载或解析原件，不覆盖人工锁定或人工意见，已确定来源的冲突只计入报告。未变化结果通过检查点跳过。规则统计不等于准确率，应结合合成回归与人工留出样本核实；后台面板展示本轮和累计改善、保留、冲突及失败数量。

页面搜索防抖 350 毫秒；主列表按运行状态每 5—15 秒刷新，失败时最多退避到 60 秒，后台页面不主动轮询。算法代码更新后必须同步更新 `CLASSIFIER_REVISION`，并重启本地交付 Worker；配置变更需重启相应服务。
