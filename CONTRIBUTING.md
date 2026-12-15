# Contributing to AI Cost Sentinel

## Getting Started

```bash
git clone https://github.com/UniqueDevJing/ai-cost-sentinel.git
cd ai-cost-sentinel

# Proxy (Python)
cd sentinel-proxy
pip install -r requirements.txt

# Dashboard (Streamlit)
cd dashboard
pip install -r requirements.txt
streamlit run app.py
```

## Development

```bash
# Run mock tests (no API key needed)
python tests/test_mock.py

# Run integration tests (needs API key)
python tests/test_sentinel.py
```

## Adding Model Pricing

Edit `sentinel-proxy/pricing.json`（单位 USD / 1M tokens）：

```json
{
  "models":   { "model-id": { "input": 1.00, "output": 3.00 } },
  "prefixes": { "model-id-": { "input": 1.00, "output": 3.00 } },
  "patterns": [ { "regex": "^model-id-\\d{8}$", "input": 1.00, "output": 3.00 } ]
}
```

匹配顺序：精确键 → 前缀（长的优先）→ 正则。缺价的模型会按零成本记录并计入
`unpriced_requests`，不会静默使用兜底价。

## Pull Request

1. Update CHANGELOG.md
2. Ensure tests pass
3. Describe what and why in the PR description
