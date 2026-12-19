"""预算告警"""

from __future__ import annotations

import asyncio
import logging
import time

import config
import httpx
from tracker.db import (
    forecast_exhaustion,
    get_budget,
    get_daily_cost_micros,
    get_monthly_cost_micros,
)

logger = logging.getLogger(__name__)

_client: httpx.AsyncClient | None = None
_client_loop = None
# (project, 阈值键) -> 上次发送时间，用于冷却去重
_last_sent: dict[tuple[str, str], float] = {}


def _get_client() -> httpx.AsyncClient:
    """复用同一个 httpx 客户端，避免每次告警都新建连接。"""
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is None or _client.is_closed or _client_loop is not loop:
        _client = httpx.AsyncClient(timeout=10)
        _client_loop = loop
    return _client


async def close_client() -> None:
    global _client, _client_loop
    if _client is not None and not _client.is_closed:
        try:
            await _client.aclose()
        except Exception:  # pragma: no cover
            logger.warning("关闭告警客户端失败", exc_info=True)
    _client = None
    _client_loop = None


def reset_cooldown() -> None:
    _last_sent.clear()


async def check_and_alert(project: str = "default"):
    budget = await get_budget(project)
    daily_micros = await get_daily_cost_micros(project)
    monthly_micros = await get_monthly_cost_micros(project)
    daily_limit = budget["daily_limit_micros"]
    monthly_limit = budget["monthly_limit_micros"]
    warnings: list[tuple[str, str]] = []

    # 多阈值（SENTINEL_ALERT_THRESHOLDS，默认 50,80,100）：每 scope 只报
    # 已跨过的最高阈值，避免同一次检查连发多条；去重键含阈值，冷却期内
    # 同阈值不重复，跨到更高阈值立即再报。
    for scope, spent, limit, label in (
        ("daily", daily_micros, daily_limit, "日"),
        ("monthly", monthly_micros, monthly_limit, "月"),
    ):
        if limit <= 0:
            continue
        pct = spent / limit * 100
        crossed = [t for t in config.ALERT_THRESHOLDS if pct >= t]
        if not crossed:
            continue
        threshold = max(crossed)
        amount = spent / config.MICROS
        cap = limit / config.MICROS
        if pct >= 100:
            msg = f"[{project}] {label}预算超支: ${amount:.2f}/${cap:.2f}（{pct:.0f}%）"
        else:
            msg = f"[{project}] {label}预算使用 {pct:.0f}%（阈值 {threshold}%）"
        if scope == "monthly":
            forecast = await forecast_exhaustion(project)
            if forecast.get("status") == "ok":
                msg += (f"；按近 {forecast['lookback_days']} 天日均预计 "
                        f"{forecast['eta_date']} 耗尽（约 {forecast['days_left']} 天）")
        warnings.append((f"{scope}_{threshold}", msg))

    messages = [msg for _, msg in warnings]

    if warnings and config.WEBHOOK_URL:
        now = time.monotonic()
        cooldown = config.ALERT_COOLDOWN
        pending = []
        for key, msg in warnings:
            last = _last_sent.get((project, key))
            if last is not None and now - last < cooldown:
                continue
            pending.append((key, msg))
        if pending:
            for key, _ in pending:
                _last_sent[(project, key)] = now
            try:
                await _get_client().post(
                    config.WEBHOOK_URL,
                    json={"text": "\n".join(msg for _, msg in pending)},
                )
            except Exception as exc:
                logger.warning("发送预算告警失败: %s", exc)
                for key, _ in pending:
                    _last_sent.pop((project, key), None)

    return messages
