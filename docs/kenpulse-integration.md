# KenPulse 本机监控

KenPulse 通过本机回环地址的 `GET /api/service-health` 读取 OARadar 业务状态。服务登记包含进程、心跳和每日运行结果；`conversion` 包含实时交付队列数量与子文件检查点，不包含 OA 正文、标题、附件内容或凭据。无需向外部服务发送资料。

应纳管五个组件：Web、`oa_knowledge.cli worker`、`oa_knowledge.local_delivery_worker`、`oa_knowledge.desktop_collection`、`oa_knowledge.cli daily-done --watch`。所有命令使用项目虚拟环境和绝对配置路径。旧版 `markdown-worker` 消费旧队列，不代表当前本地交付任务。

总览优先读取实时 `markdown_delivery` 队列；只有没有该队列时才回退到旧批量台账。界面区分任务数量、事项数量、附件成功份数。历史失败已有后续修复任务的单独统计，避免重复告警。

心跳超过两分钟未更新时状态待核实；压缩包子文件检查点超过 30 分钟或解析超时两倍（取较大者）时提示检查。检查点间隔不是卡死的充分证据，因此不会强制停止转换。监督器只对缺失进程执行既有自动恢复，不能因 HTTP 超时、登录失效或解析缓慢而反复重启活跃业务进程。

更新监控配置后只需重载 Web 和 KenPulse 监督器，不能重启当前转换或采集进程。OARadar 自身的每日计划和进程看护继续有效，进程锁避免重复消费者。每日同步时间仍以本机配置为准。
