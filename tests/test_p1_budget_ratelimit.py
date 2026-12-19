"""P1 测试：预算预留、project 级限流、定价 override/tier、时区切日、参数校验。"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio

PROXY_DIR = Path(__file__).resolve().parent.parent / "sentinel-proxy"
if str(PROXY_DIR) not in sys.path:
    sys.path.insert(0, str(PROXY_DIR))

import config
import main
from proxy import rate_limit
from scripts.sync_litellm_pricing import (
    compute_diff,
    convert_litellm_catalog,
    merge_pricing,
)
from tracker import db as tracker_db


@pytest_asyncio.fixture
async def temp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(tracker_db, "DB_PATH", tmp_path / "test.db")
    tracker_db._pool = None
    await tracker_db.init_db()
    yield
    if tracker_db._pool is not None:
        await tracker_db._pool.close()
        tracker_db._pool = None


# ============================================================
# 预算预留
# ============================================================

@pytest.mark.asyncio
async def test_concurrent_reservations_do_not_overshoot(temp_db):
    # 日预算 $1，每次预留 $0.30：并发 10 个只应放行 3 个
    await tracker_db.setup_budget("p", daily=1.0, monthly=100.0)
    results = await asyncio.gather(
        *[tracker_db.reserve_budget("p", 300_000) for _ in range(10)]
    )
    ok = [r for r in results if r["ok"]]
    rejected = [r for r in results if not r["ok"]]
    assert len(ok) == 3
    assert len(rejected) == 7
    assert all(r["scope"] == "daily" for r in rejected)
    assert await tracker_db.get_active_reserved_micros("p") == 900_000


@pytest.mark.asyncio
async def test_release_and_commit_free_reservation(temp_db):
    await tracker_db.setup_budget("p", daily=1.0, monthly=100.0)
    r1 = await tracker_db.reserve_budget("p", 900_000)
    assert r1["ok"]
    assert not (await tracker_db.reserve_budget("p", 200_000))["ok"]
    await tracker_db.release_reservation(r1["reservation_id"])
    r2 = await tracker_db.reserve_budget("p", 200_000)
    assert r2["ok"]
    await tracker_db.commit_reservation(r2["reservation_id"], 150_000)
    assert await tracker_db.get_active_reserved_micros("p") == 0


@pytest.mark.asyncio
async def test_expired_reservation_is_reclaimed(temp_db, monkeypatch):
    await tracker_db.setup_budget("p", daily=1.0, monthly=100.0)
    monkeypatch.setattr(config, "RESERVATION_TTL", -1.0)  # 立即过期
    r1 = await tracker_db.reserve_budget("p", 900_000)
    assert r1["ok"]
    monkeypatch.setattr(config, "RESERVATION_TTL", 1800.0)
    r2 = await tracker_db.reserve_budget("p", 900_000)
    assert r2["ok"]  # 过期预留不占额


@pytest.mark.asyncio
async def test_reserve_zero_amount_still_checks_exceeded(temp_db):
    await tracker_db.setup_budget("p", daily=0.001, monthly=100.0)
    await tracker_db.log_call(
        project="p", model="gpt-4o", endpoint="/chat/completions",
        cost_micros=2000, request_id="r1",
    )
    result = await tracker_db.reserve_budget("p", 0)
    assert not result["ok"] and result["scope"] == "daily"


@pytest.mark.asyncio
async def test_reject_mode_reserves_and_blocks_second_request(temp_db, monkeypatch):
    monkeypatch.setattr(config, "BUDGET_MODE", "reject")
    monkeypatch.setattr(config, "PROJECTS_MAP", {})
    monkeypatch.setattr(config, "UPSTREAM_API_KEY", "")
    monkeypatch.setattr(config, "RATE_LIMIT_RPM", 0)
    monkeypatch.setattr(config, "RATE_LIMIT_TPM", 0)
    monkeypatch.setattr(config, "RATE_LIMIT_CONCURRENCY", 0)
    rate_limit.reset()
    # 日预算只够约一次估算（gpt-4o 输入小 + max_tokens 100000 封顶 32768 输出）
    await tracker_db.setup_budget("default", daily=0.40, monthly=100.0)
    body = json.dumps({
        "model": "gpt-4o",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 100000,
    }).encode()
    fake = {
        "status_code": 200, "headers": {"content-type": "application/json"},
        "body": b"{}", "is_stream": False, "cost_micros": 1000,
        "request_id": "x", "usage_source": "upstream",
    }
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        with patch("main.forward_request", new=AsyncMock(return_value=dict(fake))):
            r1 = await client.post("/v1/chat/completions", content=body)
            assert r1.status_code == 200
            # 第一次预留未被 mock 的 forward 提交（真实 forward 才会 commit），
            # 占额仍在，第二次应被预留闸门拒绝
            r2 = await client.post("/v1/chat/completions", content=body)
            assert r2.status_code == 422
            assert r2.json()["reason"] == "budget_exceeded"


# ============================================================
# 限流
# ============================================================

def test_rpm_limit_and_remaining(monkeypatch):
    monkeypatch.setattr(config, "RATE_LIMIT_RPM", 2)
    monkeypatch.setattr(config, "RATE_LIMIT_TPM", 0)
    monkeypatch.setattr(config, "RATE_LIMIT_CONCURRENCY", 0)
    monkeypatch.setattr(config, "RATE_LIMITS_JSON", "")
    rate_limit.reset()
    a = rate_limit.check_and_acquire("p", 10, now=1000.0)
    b = rate_limit.check_and_acquire("p", 10, now=1001.0)
    c = rate_limit.check_and_acquire("p", 10, now=1002.0)
    assert a["ok"] and a["remaining"]["rpm"] == 1
    assert b["ok"] and b["remaining"]["rpm"] == 0
    assert not c["ok"] and c["reason"] == "rpm" and c["retry_after"] >= 1
    # 窗口滑出后恢复
    d = rate_limit.check_and_acquire("p", 10, now=1061.0)
    assert d["ok"]


def test_tpm_and_concurrency_limits(monkeypatch):
    monkeypatch.setattr(config, "RATE_LIMIT_RPM", 0)
    monkeypatch.setattr(config, "RATE_LIMIT_TPM", 100)
    monkeypatch.setattr(config, "RATE_LIMIT_CONCURRENCY", 1)
    monkeypatch.setattr(config, "RATE_LIMITS_JSON", "")
    rate_limit.reset()
    a = rate_limit.check_and_acquire("p", 60, now=2000.0)
    assert a["ok"]
    # 并发已满
    b = rate_limit.check_and_acquire("p", 10, now=2001.0)
    assert not b["ok"] and b["reason"] == "concurrency"
    a["lease"].release()
    # TPM: 已用 60，再来 50 超 100
    c = rate_limit.check_and_acquire("p", 50, now=2002.0)
    assert not c["ok"] and c["reason"] == "tpm"
    d = rate_limit.check_and_acquire("p", 40, now=2003.0)
    assert d["ok"] and d["remaining"]["tpm"] == 0
    d["lease"].release()


def test_per_project_rate_limit_override(monkeypatch):
    monkeypatch.setattr(config, "RATE_LIMIT_RPM", 100)
    monkeypatch.setattr(config, "RATE_LIMIT_TPM", 0)
    monkeypatch.setattr(config, "RATE_LIMIT_CONCURRENCY", 0)
    monkeypatch.setattr(
        config, "RATE_LIMITS_JSON", json.dumps({"vip": {"rpm": 1}, "bad": {"rpm": -5}})
    )
    rate_limit.reset()
    assert rate_limit.check_and_acquire("vip", 1, now=3000.0)["ok"]
    assert not rate_limit.check_and_acquire("vip", 1, now=3001.0)["ok"]
    assert rate_limit.check_and_acquire("other", 1, now=3001.0)["ok"]


@pytest.mark.asyncio
async def test_rate_limit_429_with_headers(temp_db, monkeypatch):
    monkeypatch.setattr(config, "BUDGET_MODE", "notify_only")
    monkeypatch.setattr(config, "PROJECTS_MAP", {})
    monkeypatch.setattr(config, "UPSTREAM_API_KEY", "")
    monkeypatch.setattr(config, "RATE_LIMIT_RPM", 1)
    monkeypatch.setattr(config, "RATE_LIMIT_TPM", 0)
    monkeypatch.setattr(config, "RATE_LIMIT_CONCURRENCY", 0)
    monkeypatch.setattr(config, "RATE_LIMITS_JSON", "")
    rate_limit.reset()
    fake = {
        "status_code": 200, "headers": {"content-type": "application/json"},
        "body": b"{}", "is_stream": False, "cost_micros": 0,
        "request_id": "x", "usage_source": "",
    }
    body = json.dumps({"model": "gpt-4o", "messages": [{"role": "user", "content": "a"}]}).encode()
    body2 = json.dumps({"model": "gpt-4o", "messages": [{"role": "user", "content": "b"}]}).encode()
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        with patch("main.forward_request", new=AsyncMock(return_value=dict(fake))):
            r1 = await client.post("/v1/chat/completions", content=body)
            assert r1.status_code == 200
            assert r1.headers["x-ratelimit-remaining-rpm"] == "0"
            r2 = await client.post("/v1/chat/completions", content=body2)
            assert r2.status_code == 429
            assert r2.json()["reason"] == "rate_limited"
            assert int(r2.headers["retry-after"]) >= 1


# ============================================================
# 定价：override / tier / cache_creation / 同步保护
# ============================================================

def test_pricing_override_wins_and_tier_and_creation(tmp_path):
    pricing = {
        "models": {
            "m": {"input": 2.0, "output": 4.0, "cached_input": 0.5,
                  "cache_creation": 2.5,
                  "tiers": [{"min_input_tokens": 100000, "input": 4.0,
                             "output": 8.0, "cached_input": 1.0,
                             "cache_creation": 5.0}]},
            "ov": {"input": 9.0, "output": 9.0},
        },
        "overrides": {"ov": {"input": 1.0, "output": 1.0}},
    }
    f = tmp_path / "pricing.json"
    f.write_text(json.dumps(pricing), encoding="utf-8")
    config.reload_pricing(str(f))
    try:
        assert config.resolve_price("ov") == (1.0, 1.0)
        # 基础档: 1M 输入(0.6 普通+0.3 cached+0.1 creation) 不对——用小量精确算:
        # 10000 输入: 6000*2 + 3000*0.5 + 1000*2.5 = 12000+1500+2500=16000 micro? /1M*1e6
        micros = config.calculate_cost_micros(
            "m", input_t=10_000, output_t=0, cached_t=3_000, cache_creation_t=1_000
        )
        assert micros == 16_000
        # tier 档: 200000 输入全普通 *4 = 800000 micro
        micros = config.calculate_cost_micros("m", input_t=200_000, output_t=0)
        assert micros == 800_000
    finally:
        config.reload_pricing()


def test_builtin_pricing_has_cached_input():
    # 内置表补 cached_input：缓存折扣默认生效
    detail = config.resolve_price_detail("gpt-4o")
    assert detail == (2.5, 10.0, 1.25)
    entry = config.resolve_price_entry("claude-sonnet-4-5")
    assert entry["cached_input"] == 0.30 and entry["cache_creation"] == 3.75


def test_sync_conversion_cache_creation_and_tiers():
    sample = {
        "claude-x": {
            "input_cost_per_token": 3e-6,
            "output_cost_per_token": 15e-6,
            "cache_read_input_token_cost": 0.3e-6,
            "cache_creation_input_token_cost": 3.75e-6,
            "input_cost_per_token_above_200k_tokens": 6e-6,
            "output_cost_per_token_above_200k_tokens": 22.5e-6,
        }
    }
    converted = convert_litellm_catalog(sample)
    entry = converted["claude-x"]
    assert entry["cache_creation"] == 3.75
    assert entry["tiers"] == [
        {"min_input_tokens": 200_000, "input": 6.0, "output": 22.5}
    ]


def test_sync_merge_protects_overrides_and_diff():
    existing = {
        "models": {"a": {"input": 1.0, "output": 2.0}, "keep": {"input": 5.0, "output": 5.0}},
        "overrides": {"keep": {"input": 0.1, "output": 0.1}},
    }
    synced = {
        "a": {"input": 1.5, "output": 2.0},
        "keep": {"input": 9.0, "output": 9.0},
        "new": {"input": 1.0, "output": 1.0},
    }
    diff = compute_diff(existing, synced)
    assert diff["changed"] == ["a"]
    assert diff["added"] == ["new"]
    assert diff["skipped_override"] == ["keep"]
    merged = merge_pricing(existing, synced)
    assert merged["models"]["keep"] == {"input": 5.0, "output": 5.0}
    assert merged["overrides"]["keep"] == {"input": 0.1, "output": 0.1}
    assert merged["models"]["a"]["input"] == 1.5
    assert merged["_meta"]["synced_entries"] == 3


# ============================================================
# 时区切日与参数校验
# ============================================================

def test_period_bounds_shanghai(monkeypatch):
    monkeypatch.setattr(config, "TIMEZONE", "Asia/Shanghai")
    # UTC 2026-12-19 17:00 = 上海 2026-12-20 01:00，当日界为上海 12-20 00:00 = UTC 12-19 16:00
    now = datetime(2026, 12, 19, 17, 0, tzinfo=timezone.utc)  # noqa: UP017
    start, end = tracker_db._period_bounds_utc("day", now)
    assert start == "2026-12-19 16:00:00"
    assert end == "2026-12-20 16:00:00"
    start, end = tracker_db._period_bounds_utc("month", now)
    assert start == "2026-11-30 16:00:00"
    assert end == "2026-12-31 16:00:00"


@pytest.mark.asyncio
async def test_budget_validation(temp_db):
    with pytest.raises(ValueError):
        await tracker_db.setup_budget("p", daily=-1.0, monthly=10.0)
    with pytest.raises(ValueError):
        await tracker_db.setup_budget("p", daily=float("inf"), monthly=10.0)
    with pytest.raises(ValueError):
        await tracker_db.setup_budget("p", daily=100.0, monthly=10.0)
    await tracker_db.setup_budget("p", daily=0.0, monthly=0.0)  # 0 = 不限，合法


@pytest.mark.asyncio
async def test_admin_param_validation(temp_db, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_TOKEN", "tok")
    transport = httpx.ASGITransport(app=main.app)
    headers = {"authorization": "Bearer tok"}
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        r = await client.get("/sentinel/stats?days=0", headers=headers)
        assert r.status_code == 422
        r = await client.get("/sentinel/calls?limit=100000", headers=headers)
        assert r.status_code == 422
        r = await client.post(
            "/sentinel/budget?project=default&daily=-5&monthly=10", headers=headers
        )
        assert r.status_code == 422
        r = await client.post(
            "/sentinel/budget?project=bad%20name&daily=5&monthly=10", headers=headers
        )
        assert r.status_code == 422
        r = await client.get("/sentinel/health")
        assert r.json()["timezone"] == config.TIMEZONE
        assert r.json()["version"] == "0.6.0"
