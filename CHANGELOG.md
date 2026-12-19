# Changelog

## [Unreleased]

### Fixed
- `SENTINEL_PRICING_FILE` 为空字符串时回退默认 `pricing.json`（此前
  compose 默认传空串导致价格表 0 条、全部调用按零成本记录）；价格规则数
  为 0 时启动 fail-fast；`/sentinel/health` 暴露 `pricing_rules` 并在
  0 条时返回 `status=degraded`；compose 默认指向 `/app/pricing.json`
- Dashboard 重写并拆出纯 stdlib 数据层：只读连接、缺库/缺表/损坏/空数据
  均有明确状态；费用改按 `cost_micros` 计算；展示失败调用、`usage_source`、
  疑似未计价与估算用量提示；预算按 `SENTINEL_TIMEZONE` 切日；最近调用含
  request_id/error_msg/TTFT/feature 等字段；支持 `DASHBOARD_PASSWORD`
- Compose 端口默认只绑定 `127.0.0.1`（`SENTINEL_BIND_HOST` /
  `DASHBOARD_BIND_HOST` 可覆盖），避免代理与无鉴权仪表盘默认暴露到所有网卡
- 流式 SSE 帧切分同时支持 `\n\n` 与 `\r\n\r\n`（保留原始字节），CRLF 上游
  不再因无法切帧而退化为估算用量；上游连接失败（非流式与流式握手）写入
  502 `calls` 记录并附带归因、释放预算预留，客户端仍只收到通用 502
- README 测试矩阵、徽章与 `.env.example` 补齐（136 passed / 6 skipped，
  补充 loop guard 与预留封顶环境变量说明）
- 新增 `SENTINEL_INJECT_STREAM_USAGE`（默认开）：置 0 时流式请求不注入
  `stream_options.include_usage` 且原样透传上游帧，兼容拒绝该字段的老版本
  OpenAI 兼容网关；`/sentinel/health` 暴露 `inject_stream_usage`
- Dashboard 视觉验收修复：模型成本表改为全宽展示，避免 `cost_usd` 列在
  半宽列中被裁切；最近调用记录优先展示状态/费用/用量来源并压缩列宽，
  关键指标无需横向滚动即可见

## [0.6.0] - 2026-12-19

### Added
- usage/cost 分桶双写：`calls` 新增 `usage_json`/`cost_json`（uncached/
  cached/cache_creation/output 分项 micro-USD，分项和=总额）与
  `pricing_version`（记账时固化价格表版本）；旧列保留，旧查询不破
- 归因扩展：`x-sentinel-user`/`x-sentinel-tags`（≤8）/`x-sentinel-trace-id`/
  `x-sentinel-properties`（≤8 键、仅标量）落库，不转发上游、不存 prompt；
  `GET /sentinel/attribution` 按 user/feature/session/trace/tag 聚合
- `daily_rollups`（本地日×project×model，幂等重算）+ `SENTINEL_RETENTION_DAYS`
  保留期（默认 0 不删；>0 先建 rollup 再删超期原始行）+ 复合索引；
  `GET /sentinel/rollups`、`POST /sentinel/rollups/rebuild`
- 多阈值告警 `SENTINEL_ALERT_THRESHOLDS`（默认 50,80,100，每 scope 只报
  最高已跨阈值、冷却去重）+ 月预算预计耗尽（近 7 天日均；数据不足
  返回 unknown 不编造），`/sentinel/budget` 暴露 `forecast`

## [0.5.0] - 2026-12-19

### Added
- 预算预留 reserve→commit/release（仅 `reject` 模式）：请求前按估算金额在
  SQLite 事务内占额（已落账 + 活跃预留串行判断），成功落账后 commit、
  失败 release、TTL 过期自动回收；并发请求不再同时通过检查再一起超支。
  `notify_only` 默认行为不变。422 响应附 spent/reserved/limit
- project 级限流 RPM/TPM/并发（`SENTINEL_RATE_LIMIT_*`，默认关），
  `SENTINEL_RATE_LIMITS` 按项目覆盖；超限 429 + `Retry-After` +
  `x-ratelimit-remaining-*`。单进程内存滑窗，多进程不共享计数
- 定价补全：`cache_creation` 缓存写入价与分档 `tiers`（按总输入量选档）；
  内置表补 `cached_input`/`cache_creation`（缓存折扣默认生效）；
  `overrides` 人工定价段优先且同步不覆盖；同步脚本支持 `--dry-run`
  diff 预览并在 `_meta` 记录同步时间/条目数
- 时区可配：`SENTINEL_TIMEZONE`（默认 `Asia/Shanghai`）决定日/月切日
  （此前按 UTC 切日，与本地日期错位）；存储仍为 UTC
- 参数与预算合法性校验：环境变量越界回退默认值并打 ERROR；管理接口
  `days`/`limit` 范围、项目名、预算非负/有限/日≤月校验（422）
- `calls` 表新增 `cache_creation_tokens` 列（自动迁移）；
  `/sentinel/health` 暴露 timezone 与限流配置，`/sentinel/budget`
  暴露活跃预留金额

## [0.4.0] - 2026-12-19

### Fixed
- 数据面默认鉴权（fail-closed）：新增 `SENTINEL_ALLOW_ANONYMOUS`（默认关）；未配置项目映射
  又配了 `UPSTREAM_API_KEY` 时，无有效凭证的 `/v1/*` 请求返回 401，不再是未鉴权开放代理；
  BYOK 模式（未配上游 Key、客户端自带凭证透传）保持放行；`/sentinel/health` 暴露 `anonymous_mode`
- 白名单改段级精确匹配：`chat/completions` / `completions` / `embeddings` / `models` /
  `images` / `moderations` 及子路径放行，`chatXYZ`、`..` / `.` 段、反斜杠、编码分隔符拒绝
- Docker 数据卷改挂 `/data`（不再遮蔽 `/app` 代码目录，镜像升级可生效；旧卷根目录的
  `sentinel.db` 即新路径 `/data/sentinel.db`，数据不丢）；`DB_PATH` 环境变量可覆盖库路径；
  两镜像改非 root 用户并加 HEALTHCHECK
- 记账幂等：`request_id` 改全长 uuid，`calls` 表加部分唯一索引（迁移时清理历史重复、
  保留最小 id），重复记账自动折叠
- CI 纳入网关增强与 P0 安全测试；集成测试默认跳过（`SENTINEL_INTEGRATION=1` 才跑），
  去掉硬编码百炼 workspace 端点；README 测试数字与实测一致（95 passed / 6 skipped）
- 流式改为真正的边收边发（async generator + `StreamingResponse`），不再整段缓冲
- 流式用量解析按 `\n\n` 切 SSE 帧，残帧缓存到下一块，不再因 chunk 边界静默丢 usage
- 总是向上游注入 `stream_options.include_usage=true`（覆盖客户端显式 false）；
  客户端未请求 usage 时剥离 usage-only 帧，不破坏客户端解析
- 上游始终不给 usage 时改用本地估算，并标记 `usage_source="estimated"`（不再伪装成真实用量）
- 未配置 `SENTINEL_ADMIN_TOKEN` 时管理接口一律 403（不再静默放行）；令牌比较改用 `hmac.compare_digest`
- 项目身份改为由凭证解析（`SENTINEL_PROJECTS` / `SENTINEL_PROJECTS_FILE`），忽略客户端自报的 `x-sentinel-project`；
  转发前剥离所有 `x-sentinel-*` 头
- 价格表外置为 `pricing.json`，支持精确键 / 前缀 / 正则匹配；缺价不再静默用 default，
  改为 WARNING + 零成本 + `unpriced_requests` 计数
- 金额改为整数 micro-USD 存储与聚合（`cost_micros`），启动时自动迁移并回填已有库
- 超预算硬限流返回 422（body 明确说明预算超限），原有 webhook 告警保留
- 非流式透传上游 `content-type` 等响应头；502 只回笼统错误，细节只进日志
- 告警复用 httpx 客户端，同项目同阈值增加冷却窗口（`SENTINEL_ALERT_COOLDOWN`）

### Changed
- 定价表中不存在的模型名（`claude-sonnet-4-6` / `claude-opus-4-7`）替换为真实模型 ID
- README 修正与实现不符的表述（模型数量、定价表位置、项目归属方式、管理接口鉴权）

## [0.3.0] - 2026-06-19

### Changed
- Simplified config: PRICING dict, calculate_cost function
- Async SQLite：单个共享连接（WAL 模式），并非连接池
- Admin token auth for /sentinel/* endpoints
- Path whitelist for proxy (ALLOWED_PREFIXES)
- Input validation for project names
- Streamlined forwarder with error handling
- Removed pydantic and python-dotenv dependencies

## [0.2.0] - 2026-06-17

### Added
- CSV export endpoint (`/sentinel/export/csv`)
- Model cost comparison endpoint (`/sentinel/compare`)
- Slack webhook budget alerts
- `SENTINEL_WEBHOOK_URL` environment variable for webhook configuration
- README_zh.md Chinese documentation

### Changed
- Updated README roadmap to reflect completed features

## [0.1.0] - 2026-06-16

### Added
- Initial release
- Transparent OpenAI-compatible proxy (`/v1/*`)
- Automatic token counting per request
- Built-in pricing for 20+ models
- SQLite storage (zero external dependencies)
- Streaming SSE passthrough
- Project tagging for team cost tracking
- Budget management with daily/monthly caps
- Spring Boot + Chart.js visualization dashboard
