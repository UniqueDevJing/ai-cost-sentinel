"""从 LiteLLM 开源定价库同步最新模型单价与缓存折扣价到 pricing.json。

用法:
    python scripts/sync_litellm_pricing.py
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx

LITELLM_PRICING_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
)
TARGET_PREFIXES = ("gpt-", "o1", "o3", "o4", "claude-", "deepseek-", "qwen", "gemini-")
PRICING_PATH = Path(__file__).resolve().parent.parent / "pricing.json"


def _to_per_million(raw: object) -> float | None:
    if raw is None:
        return None
    val = float(raw) * 1_000_000
    return round(val, 4) if val >= 0 else None


def convert_litellm_catalog(catalog: dict, prefixes: tuple[str, ...] = TARGET_PREFIXES) -> dict[str, dict]:
    """将 LiteLLM 原始条目转为 Sentinel 的 USD / 1M tokens 字典。"""
    models: dict[str, dict] = {}
    for name, info in catalog.items():
        if not isinstance(info, dict) or name == "sample_spec":
            continue
        short = name.split("/", 1)[-1]
        if not short.startswith(prefixes):
            continue
        in_cost = _to_per_million(info.get("input_cost_per_token"))
        out_cost = _to_per_million(info.get("output_cost_per_token"))
        if in_cost is None or out_cost is None:
            continue
        entry: dict[str, float] = {"input": in_cost, "output": out_cost}
        cached_cost = _to_per_million(info.get("cache_read_input_token_cost"))
        if cached_cost is not None:
            entry["cached_input"] = cached_cost
        models[name] = entry
    return models


def sync(url: str = LITELLM_PRICING_URL, target: Path = PRICING_PATH) -> int:
    resp = httpx.get(url, timeout=20.0)
    resp.raise_for_status()
    synced = convert_litellm_catalog(resp.json())

    existing = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
    merged_models = dict(existing.get("models") or {})
    merged_models.update(synced)
    existing["models"] = dict(sorted(merged_models.items()))

    target.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return len(synced)


if __name__ == "__main__":
    count = sync()
    print(f"Synced {count} model pricing entries into {PRICING_PATH}")
