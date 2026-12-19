"""从 LiteLLM 开源定价库同步最新模型单价与缓存折扣价到 pricing.json。

用法:
    python scripts/sync_litellm_pricing.py            # 同步并写入
    python scripts/sync_litellm_pricing.py --dry-run  # 只打印 diff 预览，不写文件

保护规则: pricing.json 的 overrides 段是人工定价，同步永不覆盖同名条目，
且运行时 overrides 优先于 models。每次同步在 _meta 记录时间与条目数。
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx

LITELLM_PRICING_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
)
TARGET_PREFIXES = ("gpt-", "o1", "o3", "o4", "claude-", "deepseek-", "qwen", "gemini-")
PRICING_PATH = Path(__file__).resolve().parent.parent / "pricing.json"

# LiteLLM 分档字段: input_cost_per_token_above_128k_tokens 等
_TIER_RE = re.compile(r"^input_cost_per_token_above_(\d+)k_tokens$")


def _to_per_million(raw: object) -> float | None:
    if raw is None:
        return None
    val = float(raw) * 1_000_000
    return round(val, 4) if val >= 0 else None


def _tiers(info: dict) -> list[dict]:
    tiers = []
    for key in info:
        m = _TIER_RE.match(key)
        if not m:
            continue
        k = m.group(1)
        tier: dict = {"min_input_tokens": int(k) * 1000}
        for src, dst in (
            (f"input_cost_per_token_above_{k}k_tokens", "input"),
            (f"output_cost_per_token_above_{k}k_tokens", "output"),
            (f"cache_read_input_token_cost_above_{k}k_tokens", "cached_input"),
            (f"cache_creation_input_token_cost_above_{k}k_tokens", "cache_creation"),
        ):
            val = _to_per_million(info.get(src))
            if val is not None:
                tier[dst] = val
        if "input" in tier or "output" in tier:
            tiers.append(tier)
    return sorted(tiers, key=lambda t: t["min_input_tokens"])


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
        entry: dict = {"input": in_cost, "output": out_cost}
        cached_cost = _to_per_million(info.get("cache_read_input_token_cost"))
        if cached_cost is not None:
            entry["cached_input"] = cached_cost
        creation_cost = _to_per_million(info.get("cache_creation_input_token_cost"))
        if creation_cost is not None:
            entry["cache_creation"] = creation_cost
        tiers = _tiers(info)
        if tiers:
            entry["tiers"] = tiers
        models[name] = entry
    return models


def compute_diff(existing: dict, synced: dict[str, dict]) -> dict:
    """同步 diff 预览：added / changed / unchanged / skipped_override。"""
    models = existing.get("models") or {}
    overrides = existing.get("overrides") or {}
    diff: dict[str, list] = {"added": [], "changed": [], "unchanged": [], "skipped_override": []}
    for name, entry in synced.items():
        if name in overrides:
            diff["skipped_override"].append(name)
        elif name not in models:
            diff["added"].append(name)
        elif models[name] != entry:
            diff["changed"].append(name)
        else:
            diff["unchanged"].append(name)
    return {k: sorted(v) for k, v in diff.items()}


def merge_pricing(existing: dict, synced: dict[str, dict]) -> dict:
    """合并同步结果：overrides 同名条目不被覆盖，其余以同步值为准。"""
    overrides = existing.get("overrides") or {}
    merged = dict(existing.get("models") or {})
    for name, entry in synced.items():
        if name in overrides:
            continue
        merged[name] = entry
    existing["models"] = dict(sorted(merged.items()))
    existing.setdefault("overrides", overrides)
    existing["_meta"] = {
        "synced_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),  # noqa: UP017
        "source": LITELLM_PRICING_URL,
        "synced_entries": len(synced),
        "override_entries": len(overrides),
    }
    return existing


def sync(url: str = LITELLM_PRICING_URL, target: Path = PRICING_PATH, dry_run: bool = False) -> dict:
    resp = httpx.get(url, timeout=20.0)
    resp.raise_for_status()
    synced = convert_litellm_catalog(resp.json())

    existing = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
    diff = compute_diff(existing, synced)
    if not dry_run:
        merged = merge_pricing(existing, synced)
        target.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"synced": len(synced), "diff": diff, "dry_run": dry_run}


if __name__ == "__main__":
    result = sync(dry_run="--dry-run" in sys.argv)
    diff = result["diff"]
    print(
        f"{'[dry-run] ' if result['dry_run'] else ''}Synced {result['synced']} entries: "
        f"added={len(diff['added'])} changed={len(diff['changed'])} "
        f"unchanged={len(diff['unchanged'])} skipped_override={len(diff['skipped_override'])}"
    )
    for name in diff["changed"]:
        print(f"  changed: {name}")
    for name in diff["skipped_override"]:
        print(f"  skipped (override): {name}")
