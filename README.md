<div align="center">

# AI Cost Sentinel

**一行 `base_url` 切换，把每一次 LLM 调用的 Token 与费用变成可观测、可设预算、可复盘的数据。**

架在你应用和 AI 服务之间的轻量 API 代理：不改业务代码、不接 SDK，自动记录每次调用的 Token 消耗与费用。

支持 OpenAI、DeepSeek、Qwen、Claude 等所有 OpenAI 兼容接口。

[![CI](https://github.com/UniqueDevJing/ai-cost-sentinel/actions/workflows/python-test.yml/badge.svg)](https://github.com/UniqueDevJing/ai-cost-sentinel/actions/workflows/python-test.yml)
[![Tests](https://img.shields.io/badge/tests-139%20passed-brightgreen.svg)](#测试与质量)
[![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![FastAPI](https://img.shields.io/badge/FastAPI-proxy-009688.svg)](https://fastapi.tiangolo.com/)
[![SQLite](https://img.shields.io/badge/storage-SQLite-003B57.svg)](https://www.sqlite.org/)
[![Streamlit](https://img.shields.io/badge/dashboard-Streamlit-FF4B4B.svg)](https://streamlit.io/)

<img src="docs/assets/flow.svg" alt="ai-cost-sentinel 数据流：应用经代理到上游 LLM API，用量落 SQLite，供仪表盘与告警使用" width="960">

</div>

## 目录

- [30 秒看懂](#30-秒看懂)
- [快速开始](#快速开始)
- [它是怎么工作的](#它是怎么工作的)
- [部署拓扑](#部署拓扑)
- [功能状态一览](#功能状态一览)
- [配置项](#配置项)
- [API 端点](#api-端点)
- [定价表与费用可视化](#定价表与费用可视化)
- [数据模型](#数据模型)
- [仪表盘](#仪表盘)
- [测试与质量](#测试与质量)
- [已知限制](#已知限制)
- [项目结构](#项目结构)
- [License](#license)

## 30 秒看懂

| 你关心的问题 | Sentinel 的回答 | 怎么做到的 |
|---|---|---|
| 这个月 API 花了多少钱？ | `/sentinel/stats` + 仪表盘趋势图 | 每次调用落 SQLite，按项目/模型/天聚合 |
| 哪个功能/团队最烧钱？ | `project` 维度拆分 + `/sentinel/compare` | 项目身份由**凭证**解析，客户端无法伪造 |
| 快超支了怎么办？ | Webhook 告警（默认只通知）+ 可切 `reject` 硬拦截（HTTP 422） | 日/月双预算闸门，告警自带冷却防风暴 |
| 流式输出会被破坏吗？ | 不会 | 真·边收边发透传，自动注入 `stream_options.include_usage` 拿真实用量 |
| 新模型没配价格会乱算吗？ | 不会静默按兜底价计费 | 记零成本 + WARNING + `unpriced_requests` 计数暴露缺口；支持 `scripts/sync_litellm_pricing.py` 一键同步 LiteLLM 定价库 |
| Prompt Caching 折扣怎么算？ | 自动按 `cached_input` 折扣价核减 | 兼容 OpenAI `prompt_tokens_details.cached_tokens` 与 DeepSeek `prompt_cache_hit_tokens` |
| Agent 死循环刷穿额度怎么办？ | 滑窗熔断止损（HTTP 429） | 默认 60 秒内同会话重复请求超 5 次自动拦截（`SENTINEL_LOOP_GUARD_LIMIT` 可调） |
| 怎么排查哪个功能慢、哪轮最烧钱？ | 按 `feature` / `session_id` 归因 + `ttft_ms` | 透传剥离 `x-sentinel-feature` / `x-sentinel-session` 落库，流式记录首字延迟 |

## 快速开始

一共就两步。

**1. 启动代理**

```bash
cd sentinel-proxy
pip install -r requirements.txt
export SENTINEL_ADMIN_TOKEN=$(openssl rand -hex 16)   # 不设则管理接口全部 403
python main.py   # 跑在 :8000
```

**2. 改一行 `base_url`**

```diff
- client = OpenAI(base_url="https://api.openai.com/v1", api_key="sk-xxx")
+ client = OpenAI(base_url="http://localhost:8000/v1", api_key="sk-xxx")
```

完事。之后每次调用都会被记录——用了多少 Token、花了多少钱，全能看到。

<details>
<summary>或者用 Docker Compose 一键起（代理 + 仪表盘）</summary>

```bash
cp .env.example .env    # 填好 UPSTREAM_BASE_URL / UPSTREAM_API_KEY / SENTINEL_ADMIN_TOKEN / SENTINEL_PROJECTS
# 注意：配了 UPSTREAM_API_KEY 又未配 SENTINEL_PROJECTS 时数据面默认 fail-closed（无凭证 401），
# 客户端需出示映射凭证（或上游 Key 本身）；仅可信内网才设 SENTINEL_ALLOW_ANONYMOUS=1
docker compose up -d --build
# 代理 :8000 · 仪表盘 :8501（默认仅绑定 127.0.0.1；远程访问需设置 BIND_HOST/DASHBOARD_PASSWORD 并加 HTTPS）
```

</details>

## 它是怎么工作的

```mermaid
sequenceDiagram
    autonumber
    participant App as 你的应用 (OpenAI SDK)
    participant P as sentinel-proxy :8000
    participant DB as SQLite
    participant Up as 上游 LLM API

    App->>P: POST /v1/chat/completions (Authorization: Bearer sk-xxx)
    P->>P: 剥离 x-sentinel-* 头 · 由凭证解析 project
    P->>DB: 查询日/月预算
    alt reject 模式且已超预算
        P-->>App: 422 预算超限（附明确原因）
    else 放行
        P->>Up: 转发（注入 stream_options.include_usage）
        Up-->>P: 响应 / SSE 流（边收边发）
        P-->>App: 原样透传响应
        P->>P: 解析 usage 计算费用（整数 micro-USD）
        alt 上游未返回 usage
            P->>P: 本地估算并标记 usage_source=estimated
        end
        P->>DB: 写入 calls 记录
        P-)P: 达到预算阈值？按冷却窗口触发 Webhook
    end
```

请求处理链路：

```mermaid
flowchart LR
    A["你的应用<br/>OpenAI SDK"] -->|"POST /v1/*"| B["白名单校验<br/>chat · completions · embeddings<br/>models · images · moderations"]
    B --> C["凭证 → 项目<br/>忽略客户端自报头"]
    C --> D{"预算闸门<br/>reject 模式?"}
    D -->|"超限"| E["422 拒绝"]
    D -->|"放行 / notify_only"| F["转发上游<br/>注入 include_usage"]
    F --> G["解析 usage<br/>micro-USD 记账"]
    G --> H[("SQLite<br/>calls + budgets")]
    G --> I["Webhook 告警<br/>冷却窗口防风暴"]
    H --> J["REST 查询<br/>stats / calls / budget / export"]
    H --> K["Streamlit 仪表盘<br/>:8501"]
```

## 部署拓扑

```mermaid
flowchart TB
    subgraph Clients["业务侧"]
        A1["服务 A<br/>api_key sk-team-a"]
        A2["服务 B<br/>api_key sk-team-b"]
        A3["本地脚本<br/>api_key sk-local"]
    end

    subgraph Sentinel["sentinel-proxy :8000"]
        P["FastAPI 代理<br/>鉴权 · 预算 · 转发 · 记账"]
        DB[("sentinel.db<br/>WAL 模式")]
        P --- DB
    end

    subgraph Upstreams["上游 LLM 提供商"]
        U1["OpenAI 兼容接口<br/>OpenAI / DeepSeek / Qwen / 智谱 …"]
    end

    subgraph Ops["运维面"]
        D["Streamlit 仪表盘 :8501"] --> DB
        W["Webhook 接收端<br/>Slack / 钉钉 / 自建"] 
        Admin["管理员<br/>Bearer Token"] -->|"stats · budget · csv"| P
    end

    A1 -->|"project=team-a"| P
    A2 -->|"project=team-b"| P
    A3 -->|"project=default"| P
    P --> U1
    P -.->|"预算告警"| W

    classDef store fill:#131e36,stroke:#38bdf8,color:#e2e8f0;
    class DB store;
```

> 多实例部署时注意：SQLite 为单文件库，适合单机 + 日均十万次以内；更高并发请换 PostgreSQL（见[已知限制](#已知限制)）。

## 功能状态一览

| 能力 | 状态 | 说明 |
|---|:---:|---|
| 透明代理转发 | 稳定 | 仅白名单路径段级匹配（`chat/completions` / `completions` / `embeddings` / `models` / `images` / `moderations` 及子路径），`chatXYZ`、`..` 段等拒绝，其余 404 |
| 数据面鉴权 | 稳定 | 配了上游 Key 又未配项目映射时默认 fail-closed：无有效凭证返回 401，防未鉴权开放代理；`SENTINEL_ALLOW_ANONYMOUS=1` 显式放行（仅可信内网），BYOK 模式保持透传 |
| Token 与费用统计 | 稳定 | 内置 11 个模型，整数 micro-USD 存储与聚合，避免浮点误差 |
| 真流式透传 | 稳定 | async generator 边收边发；按 `\n\n` 切 SSE 帧解析 usage，残帧缓存不丢 |
| 上游 usage 自动开启 | 稳定 | 总是注入 `stream_options.include_usage=true`；客户端没要 usage 时剥离 usage-only 帧 |
| 用量估算兜底 | 稳定 | 上游不给 usage 时本地估算，记录 `usage_source=estimated` 不伪装真实账单 |
| 按项目拆分 | 稳定 | `SENTINEL_PROJECTS` / `SENTINEL_PROJECTS_FILE` 凭证映射；未配置时见数据面鉴权（匿名/BYOK 归 `default`） |
| 日/月预算 | 稳定 | 默认 `notify_only`（只告警）；`reject` 模式先按估算金额预留占额（reserve→commit/release，SQLite 事务串行判断），并发不一起超支，超限 422 |
| 项目级限流 | 稳定 | RPM/TPM/并发三维（默认关，0=不限），超限 429 + `Retry-After` + `x-ratelimit-remaining-*`；单进程内存滑窗，多进程不共享计数 |
| 时区切日 | 稳定 | `SENTINEL_TIMEZONE`（默认 `Asia/Shanghai`）决定日/月预算划界，存储仍为 UTC |
| Webhook 告警 | 稳定 | 同项目同阈值冷却窗口（默认 3600s）防告警风暴 |
| 管理接口鉴权 | 稳定 | 未配置 `SENTINEL_ADMIN_TOKEN` 时一律 403；比较用 `hmac.compare_digest` |
| 外置定价表 | 稳定 | `pricing.json`：`overrides` 人工价 → 精确键 → 前缀 → 正则；含 `cached_input`/`cache_creation`/分档 tiers；缺价记零成本并计数；同步脚本 `--dry-run` 预览 diff 且不覆盖 overrides |
| CSV 导出 / 模型对比 | 稳定 | `/sentinel/export/csv`、`/sentinel/compare` |
| Streamlit 仪表盘 | 稳定 | 趋势、按模型分布、预算水位（超 80% 预警 / 100% 超支） |
| 健康检查 | 稳定 | `GET /sentinel/health` 无需鉴权，返回版本、模式与配置状态 |

## 配置项

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `UPSTREAM_BASE_URL` | `https://api.openai.com/v1` | 被代理的上游 API 地址 |
| `UPSTREAM_API_KEY` | 空 | 上游密钥（如上游本身需要鉴权） |
| `UPSTREAM_TIMEOUT` | `120` | 上游请求超时（秒） |
| `SENTINEL_INJECT_STREAM_USAGE` | `1`（开） | 流式请求注入 `stream_options.include_usage=true`；老网关不认该字段返回 400 时设 `0` 关闭（此时用量多按本地估算） |
| `SENTINEL_ADMIN_TOKEN` | 空 | `/sentinel/*` 管理端点 Bearer Token；留空 = 全部 403 |
| `SENTINEL_BUDGET_MODE` | `notify_only` | `notify_only` 仅告警；`reject` 超预算拒绝（422） |
| `SENTINEL_PROJECTS` | 空 | JSON 字符串：`{"sk-team-a-xxx": "team-a"}` |
| `SENTINEL_PROJECTS_FILE` | 空 | 同上内容的 JSON 文件路径 |
| `SENTINEL_PRICING_FILE` | `sentinel-proxy/pricing.json` | 自定义价格表路径；留空/未设置时回退默认价格表，加载后规则数为 0 时服务拒绝启动（防止静默零成本记账） |
| `SENTINEL_WEBHOOK_URL` | 空 | 告警推送地址（留空则不推送） |
| `SENTINEL_ALERT_COOLDOWN` | `3600` | 同项目同阈值告警冷却窗口（秒） |
| `SENTINEL_ALLOW_ANONYMOUS` | `0`（关） | 数据面匿名放行开关；配了上游 Key 又未配项目映射时默认拒绝无凭证请求（401），仅可信内网才设 `1` |
| `SENTINEL_TIMEZONE` | `Asia/Shanghai` | 日/月预算与统计的切日时区（IANA 名，非法回退 UTC 并打 ERROR） |
| `SENTINEL_RATE_LIMIT_RPM` / `_TPM` / `_CONCURRENCY` | `0`（不限） | 项目级限流：每分钟请求数 / 估算 token 数 / 在途并发；单进程计数 |
| `SENTINEL_RATE_LIMITS` | 空 | 按项目覆盖限流的 JSON：`{"team-a": {"rpm": 60, "tpm": 100000, "concurrency": 4}}` |
| `SENTINEL_RESERVATION_TTL` | `1800` | reject 模式预算预留的过期秒数（防进程崩溃占额泄漏） |
| `SENTINEL_RESERVE_DEFAULT_OUTPUT_TOKENS` | `1024` | 请求未带 `max_tokens` 时预留估算的输出 token |
| `SENTINEL_RESERVE_MAX_OUTPUT_TOKENS` | `32768` | 预留输出 token 的封顶值（防客户端填天文数字 `max_tokens`） |
| `SENTINEL_LOOP_GUARD_LIMIT` / `SENTINEL_LOOP_GUARD_WINDOW` | `5` / `60` | 同会话重复请求熔断：窗口秒数内超过次数返回 429；`LIMIT=0` 关闭 |
| `SENTINEL_ALERT_THRESHOLDS` | `50,80,100` | 多阈值告警百分比（逗号分隔）；每 scope 只报已跨过的最高阈值，冷却期内同阈值不重复 |
| `SENTINEL_RETENTION_DAYS` | `0`（不删） | 原始 `calls` 保留天数；>0 时启动/手动重建先生成 `daily_rollups` 再删超期行，聚合不丢 |
| `DB_PATH` | `sentinel-proxy/sentinel.db` | SQLite 库路径（代理与仪表盘共用；Docker 下为 `/data/sentinel.db`） |
| `SENTINEL_BIND_HOST` / `SENTINEL_PORT` | `127.0.0.1` / `8000` | Compose 代理发布地址；默认仅本机回环，对外暴露请显式改 `0.0.0.0` 并做好网络鉴权 |
| `DASHBOARD_BIND_HOST` / `DASHBOARD_PORT` | `127.0.0.1` / `8501` | Compose 仪表盘发布地址；默认仅本机回环 |
| `DASHBOARD_PASSWORD` | 空 | 仪表盘访问密码（设置后需先登录）；对外暴露时务必设置并配合 HTTPS/反向代理 |

> `reject` 模式按「估算输入 + `max_tokens`（封顶 32768）」预留占额，实际成本落账后提交预留；
> 估算偏大时可能提前拒绝（宁可早拒不超支），可调 `SENTINEL_RESERVE_*` 或让客户端带准确的 `max_tokens`。
> 切到 `reject` 之前请先用 `POST /sentinel/budget` 为每个项目显式设置日/月预算：
> 没有预算记录时服务按内置默认值（日 $5 / 月 $50）判断，直接切 `reject` 可能把正常流量拦在 $5/天。

## API 端点

| 方法 | 路径 | 鉴权 | 说明 |
|:---:|---|:---:|---|
| `*` | `/v1/chat/completions` 等 | 透传 | 白名单路径透明代理 |
| `GET` | `/sentinel/health` | 公开 | 版本、`budget_mode`、是否配置管理鉴权/项目映射、`anonymous_mode`、`unpriced_requests`、`pricing_rules`（当前价格规则数，0 时状态为 `degraded`） |
| `GET` | `/sentinel/stats?project=&days=` | Bearer | 汇总统计 + 预算水位 + 缺价计数 |
| `GET` | `/sentinel/calls?limit=&project=` | Bearer | 最近调用明细 |
| `GET` | `/sentinel/budget?project=` | Bearer | 预算配置与当日/当月消耗、占比 |
| `POST` | `/sentinel/budget?project=&daily=&monthly=` | Bearer | 设置预算 |
| `GET` | `/sentinel/export/csv?project=&days=` | Bearer | 导出 CSV |
| `GET` | `/sentinel/compare?project=&days=` | Bearer | 按模型横向对比 |
| `GET` | `/sentinel/rollups?project=&days=` | Bearer | 日×模型聚合（daily_rollups） |
| `POST` | `/sentinel/rollups/rebuild` | Bearer | 重算 rollups 并应用保留期清理 |
| `GET` | `/sentinel/attribution?project=&days=&dimension=` | Bearer | 按 user/feature/session/trace/tag 聚合成本 |

```bash
export T="Authorization: Bearer $SENTINEL_ADMIN_TOKEN"

# 看统计
curl -H "$T" "http://localhost:8000/sentinel/stats?days=30"

# 设预算
curl -X POST -H "$T" "http://localhost:8000/sentinel/budget?project=myapp&daily=10&monthly=200"

# 导出 CSV
curl -H "$T" "http://localhost:8000/sentinel/export/csv?project=myapp&days=30" > costs.csv
```

## 归因与分桶记账（P2）

每笔调用双写：旧列（`input_tokens`/`cost_micros` 等，旧查询不破）+ 分桶
`usage`/`cost_breakdown`（uncached/cached/cache_creation/output 分项
micro-USD，分项和=总额）+ `pricing_version`（记账时固化的价格表版本，
`_meta.version/synced_at` 或文件内容哈希），事后可追溯每笔成本口径。

客户端可带归因头（不转发上游、不存 prompt 原文，超限/非法丢弃该维度
不拒绝请求）：`x-sentinel-user`、`x-sentinel-tags`（逗号分隔 ≤8 个）、
`x-sentinel-trace-id`、`x-sentinel-properties`（JSON 对象 ≤8 键、仅标量值）。
`GET /sentinel/attribution?dimension=user|feature|session|trace|tag` 聚合。

`daily_rollups` 按本地日×project×model 聚合，`POST /sentinel/rollups/rebuild`
幂等重算；`SENTINEL_RETENTION_DAYS>0` 时先建 rollup 再删超期原始行。
月预算告警附预计耗尽日期（近 7 天日均推算；有消费天数 <3 时明确
`status=unknown`，不编造）。`/sentinel/budget` 同步暴露 `forecast`。

## 定价表与费用可视化

`pricing.json` 内置 11 个模型（单位：USD / 1M tokens）：

| 模型 | 输入 /1M | 输出 /1M | 输出:输入 倍率 |
|---|:---:|:---:|:---:|
| gpt-4o-mini | $0.15 | $0.60 | 4x |
| gpt-4o | $2.50 | $10.00 | 4x |
| gpt-4-turbo | $10.00 | $30.00 | 3x |
| claude-haiku-4-5 | $1.00 | $5.00 | 5x |
| claude-sonnet-4-5 | $3.00 | $15.00 | 5x |
| claude-opus-4-1 | $15.00 | $75.00 | 5x |
| deepseek-chat | $0.27 | $1.10 | 4x |
| deepseek-reasoner | $0.55 | $2.19 | 4x |
| qwen-turbo | $0.30 | $0.60 | 2x |
| qwen-plus | $0.80 | $2.80 | 3.5x |
| qwen-max | $2.40 | $9.60 | 4x |

输入单价对比（条越短越省，每字符 ≈ $0.375）：

```
claude-opus-4-1   ████████████████████████████████████████  $15.00
gpt-4-turbo       ███████████████████████████               $10.00
claude-sonnet-4-5 ████████                                  $ 3.00
gpt-4o            ███████                                   $ 2.50
qwen-max          ██████                                    $ 2.40
claude-haiku-4-5  ███                                       $ 1.00
qwen-plus         ██                                        $ 0.80
deepseek-reasoner █                                         $ 0.55
qwen-turbo        █                                         $ 0.30
deepseek-chat     █                                         $ 0.27
gpt-4o-mini       ▌                                         $ 0.15
```

加模型或调价只需编辑 `pricing.json`（支持三种匹配：`models` 精确键 → `prefixes` 前缀 → `patterns` 正则）。
**缺价的模型不会静默按兜底价计费**：请求按零成本记录、打 WARNING，并计入 `/sentinel/health` 与 `/sentinel/stats` 的 `unpriced_requests`，方便发现价格表缺口。

## 数据模型

```mermaid
erDiagram
    CALLS {
        int id PK
        text request_id
        text project "由凭证解析"
        text model
        text endpoint
        int input_tokens
        int output_tokens
        real cost_usd
        int cost_micros "整数 micro-USD，权威值"
        text usage_source "upstream | estimated"
        int latency_ms
        int status_code
        text error_msg
        text created_at
    }
    BUDGETS {
        text project PK
        real daily_limit "默认 5.0"
        real monthly_limit "默认 50.0"
        int daily_limit_micros
        int monthly_limit_micros
        text updated_at
    }
    CALLS }o--|| BUDGETS : "project 聚合对比"
```

## 仪表盘

```bash
pip install streamlit pandas
streamlit run dashboard/app.py   # → http://localhost:8501
```

![dashboard](demo.png)

- 侧边栏按项目与天数筛选；数据库不存在 / 结构未迁移 / 读取失败 / 无数据时有明确提示
- 顶部指标：总调用次数 / 总费用（micro-USD 换算）/ 使用模型数 / 失败调用数 / 预算状态
- 预算水位：日/月占比，≥80% 预警、≥100% 标红；按 `SENTINEL_TIMEZONE` 切日，与代理口径一致
- 对 `usage_source=estimated`（本地估算）与疑似未计价调用（`priced=false`）给出显式提示
- 最近调用含 request_id、status_code、error_msg、usage_source、TTFT、cached_tokens 等
- 设置 `DASHBOARD_PASSWORD` 后启用密码门禁（`hmac.compare_digest` 比较）；未设置时请仅监听回环地址
- 趋势折线、按模型费用分布、CSV 导出（详见 `dashboard/app.py` 与纯数据层 `dashboard/data.py`）

## 测试与质量

| 套件 | 规模 | 覆盖重点 |
|---|:---:|---|
| `tests/test_mock.py` | 27 | Mock 代理、健康检查、管理接口 |
| `tests/test_fixes.py` | 28 | 真流式、SSE 残帧、usage 注入/剥离、管理鉴权、响应保真、502 不泄露 |
| `tests/test_gateway_enhancements.py` | 4 | 网关增强（ budgeting/headers 等） |
| `tests/test_p0_security.py` | 36 | 路径白名单、数据面 fail-closed、头剥离、定价表缺价可见等 |
| `tests/test_p1_budget_ratelimit.py` | 16 | 预算预留并发、项目级限流、pricing override/tier、时区切日、参数校验 |
| `tests/test_p1_forwarder_resilience.py` | 4 | CRLF SSE 帧解析与切断、流式 usage 剥离、上游失败 502 落账与预留释放 |
| `tests/test_p2_rollups_attribution.py` | 11 | daily_rollups、保留期清理、归因分桶、预计耗尽、多阈值告警 |
| `tests/test_p2_stream_usage_toggle.py` | 3 | 关闭 `include_usage` 注入时请求原样透传、usage 保留/估算标记、health 暴露开关 |
| `tests/test_pricing_config.py` | 4 | 价格表路径空串回退、启动 fail-fast、health pricing_rules |
| `tests/test_dashboard_data.py` | 6 | 只读连接、缺库/缺表、密码比较、时区切日、总览聚合与 CSV |
| CI 门禁合计 | **139 用例** | `.github/workflows/python-test.yml` 在 Python 3.10 / 3.11 / 3.12 上全量运行 |
| 集成测试（默认跳过） | 6 用例 | `SENTINEL_INTEGRATION=1 python -m pytest tests/test_sentinel.py -v`（需真实 API Key 与本地代理） |

- CI（`.github/workflows/python-test.yml`）在 **Python 3.10 / 3.11 / 3.12** 三版本矩阵上运行：语法检查 → 导入验证 → 139 个测试（不触网）。全量 `python -m pytest tests/ -q` 为 **139 passed / 6 skipped**（集成测试默认跳过）。
- 回归测试覆盖：流式真透传（LF/CRLF 帧）、SSE 残帧解析、`include_usage` 注入与 usage-only 帧剥离、上游连接失败 502 落账与预留释放、估算兜底标记、管理鉴权 403/`compare_digest`、凭证→项目解析与 `x-sentinel-*` 头剥离、外置定价表回退/启动校验/缺价计数、micro-USD 记账与迁移、422 预算拦截、告警冷却、仪表盘只读数据层。

## 已知限制

- SQLite 不适合高并发（单写者），日均十万次以内够用，超了换 PostgreSQL
- 定价表需要手动维护，API 调价后要改 `pricing.json`
- 上游不给 usage 时（老版本 OpenAI 兼容接口），流式请求的用量是**本地估算**，记录里 `usage_source=estimated`，请勿当作真实账单
- 未显式设置预算的项目按内置默认值（日 $5 / 月 $50）判断
- 仪表盘要单独起一条命令（或使用 Docker Compose）
- 仅代理白名单内的 OpenAI 风格路径；非 OpenAI 协议（如 Anthropic 原生 `/v1/messages`）暂不支持

## 项目结构

```
ai-cost-sentinel/
├── sentinel-proxy/            # FastAPI 代理
│   ├── main.py                #   路由：/v1/* 代理 + /sentinel/* 管理
│   ├── config.py              #   配置、外置定价表加载、凭证→项目映射
│   ├── pricing.json           #   11 个模型价格（models / prefixes / patterns）
│   ├── proxy/forwarder.py     #   白名单、头剥离、真流式转发、SSE usage 解析
│   ├── tracker/db.py          #   SQLite（WAL）: calls + budgets, micro-USD
│   └── alerter/budget.py      #   预算判定与 Webhook 告警（冷却）
├── dashboard/                 # Streamlit 成本仪表盘
├── tests/                     # 139 个 CI 用例 + 6 个集成测试（默认跳过）
├── docs/assets/flow.svg       # README 动效数据流图
├── docker-compose.yml         # 代理 + 仪表盘一键部署
├── .env.example               # 全部环境变量说明
└── CHANGELOG.md
```

## License

MIT
