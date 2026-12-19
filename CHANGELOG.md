# Changelog

## [Unreleased]

### Security & Deployment (P0)
- `SENTINEL_PRICING_FILE` 为空字符串时回退默认 `pricing.json`；启动时校验价格表非空，避免默认部署静默零计费
- Docker 数据卷改为 `/data`（`SENTINEL_DB_PATH=/data/sentinel.db`），代码与数据库分离，修复 `up --build` 后旧卷遮蔽新代码
- Docker Compose 代理与看板默认仅绑定 `127.0.0.1`，可通过 `SENTINEL_BIND_HOST` / `DASHBOARD_BIND_HOST` 显式放开；看板支持可选 `DASHBOARD_PASSWORD`
- 代理路径白名单改为按路径首段精确匹配，拒绝 `..` / 反斜杠 / 空白，修复 `/v1/modelsXYZ` 前缀绕过
- 管理接口参数校验：预算必须为有限正数，`limit` 1..1000，`days` 1..3650，`project` 限制字符集
- 上游连接失败 502、404、401、422 拒绝请求均写入 `calls`，不再丢失故障与拦截审计
- 看板补充数据库缺失/未初始化/读取错误提示，统一按 `cost_micros` 汇总，展示 `usage_source`、零成本提示与错误信息
- 新增 `tests/test_hardening.py` 并接入 CI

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
