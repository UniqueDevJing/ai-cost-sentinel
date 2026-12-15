# AI Cost Sentinel

> 一行 `base_url` 切换，把每一次 LLM 调用的 Token 与费用变成可观测、可设预算、可复盘的数据。

一个 API 代理，架在你应用和 AI 服务之间，自动记录每次调用的 Token 消耗和费用。不用改业务代码，不用接 SDK，只改一行 `base_url`。

支持 OpenAI、DeepSeek、Qwen、智谱等等所有 OpenAI 兼容接口。

[![CI](https://github.com/UniqueDevJing/ai-cost-sentinel/actions/workflows/python-test.yml/badge.svg)](https://github.com/UniqueDevJing/ai-cost-sentinel/actions/workflows/python-test.yml)
[![Python](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

## 怎么用

一共就两步。

启动代理：

```bash
cd sentinel-proxy
pip install -r requirements.txt
export SENTINEL_ADMIN_TOKEN=$(openssl rand -hex 16)   # 不设则管理接口全部 403
python main.py   # 跑在 :8000
```

然后把代码里的 `base_url` 改一下：

```diff
- client = OpenAI(base_url="https://api.openai.com/v1", api_key="sk-xxx")
+ client = OpenAI(base_url="http://localhost:8000/v1", api_key="sk-xxx")
```

完事。之后每次调用都会被记录——用了多少 Token、花了多少钱，全能看到。

## 有什么功能

- 代理透明转发，你的代码不用动
- 自动算 Token 消耗和费用，内置 11 个模型的定价表（外置在 `sentinel-proxy/pricing.json`，支持精确键 / 前缀 / 正则匹配）
- 可以设日/月预算，超了自动拦截（`SENTINEL_BUDGET_MODE=reject`，返回 422）或者只通知（默认 `notify_only`）
- 流式响应真流式透传（边收边发），并自动向上游注入 `stream_options.include_usage` 以拿到真实用量
- 按项目追踪成本：项目身份由**凭证**解析（`SENTINEL_PROJECTS` / `SENTINEL_PROJECTS_FILE`），客户端自报的 `x-sentinel-project` 会被忽略；未配置映射时一律归入 `default`
- 自带 Streamlit 仪表盘，看趋势和分布

```bash
# 看统计（管理接口需要 Bearer Token）
curl -H "Authorization: Bearer $SENTINEL_ADMIN_TOKEN" \
  "http://localhost:8000/sentinel/stats?days=30"

# 设预算
curl -X POST -H "Authorization: Bearer $SENTINEL_ADMIN_TOKEN" \
  "http://localhost:8000/sentinel/budget?project=myapp&daily=10&monthly=200"

# 导出 CSV
curl -H "Authorization: Bearer $SENTINEL_ADMIN_TOKEN" \
  "http://localhost:8000/sentinel/export/csv?project=myapp&days=30" > costs.csv
```

凭证 → 项目映射（JSON）：

```bash
export SENTINEL_PROJECTS='{"sk-team-a-xxx": "team-a", "sk-team-b-xxx": "team-b"}'
# 或 export SENTINEL_PROJECTS_FILE=/etc/sentinel/projects.json
```

仪表盘单独启动：

```bash
pip install streamlit pandas
streamlit run dashboard/app.py   # → :8501
```

## 定价参考

| 模型 | 输入 /1M | 输出 /1M |
|------|:------:|:------:|
| gpt-4o | $2.50 | $10.00 |
| gpt-4o-mini | $0.15 | $0.60 |
| gpt-4-turbo | $10.00 | $30.00 |
| claude-sonnet-4-5 | $3.00 | $15.00 |
| claude-haiku-4-5 | $1.00 | $5.00 |
| claude-opus-4-1 | $15.00 | $75.00 |
| deepseek-chat | $0.27 | $1.10 |
| qwen-plus | $0.80 | $2.80 |
| qwen-turbo | $0.30 | $0.60 |

更多模型在 `sentinel-proxy/pricing.json` 里加（支持 `models` 精确键、`prefixes` 前缀、`patterns` 正则）。
**缺价的模型不会静默按兜底价计费**：该请求按零成本记录、打 WARNING，并计入 `/sentinel/health` 与 `/sentinel/stats` 里的 `unpriced_requests`，方便发现价格表缺口。

## 架构

```
你的应用 → sentinel-proxy (:8000) → 上游 AI API
                ↓
         SQLite（调用记录 + 预算配置）
                ↓
    Streamlit 仪表盘 (:8501)
```

## 已知限制

- SQLite 不适合高并发，日均十万次以内够用，超了换 PostgreSQL
- 定价表需要手动维护，API 调价后要改 `pricing.json`
- 上游不给 usage 时（老版本 OpenAI 兼容接口），流式请求的用量是**本地估算**，记录里 `usage_source=estimated`，请勿当作真实账单
- 仪表盘要单独起一条命令

## License

MIT
