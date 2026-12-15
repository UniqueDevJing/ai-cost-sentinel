"""预算告警"""

from __future__ import annotations
import asyncio
import logging
import time

import httpx

import config
from tracker.db import get_daily_cost_micros, get_monthly_cost_micros, get_budget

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
    daily = daily_micros / config.MICROS
    monthly = monthly_micros / config.MICROS
    warnings: list[tuple[str, str]] = []

    if daily_limit > 0:
        pct = daily_micros / daily_limit * 100
        if pct >= 100:
            warnings.append(("daily_100", f"[{project}] 日预算超支: ${daily:.2f}/${daily_limit / config.MICROS:.2f}"))
        elif pct >= 80:
            warnings.append(("daily_80", f"[{project}] 日预算使用 {pct:.0f}%"))

    if monthly_limit > 0:
        pct = monthly_micros / monthly_limit * 100
        if pct >= 100:
            warnings.append(("monthly_100", f"[{project}] 月预算超支: ${monthly:.2f}/${monthly_limit / config.MICROS:.2f}"))
        elif pct >= 80:
            warnings.append(("monthly_80", f"[{project}] 月预算使用 {pct:.0f}%"))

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
