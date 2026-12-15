# Changelog

## [Unreleased]

### Fixed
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
