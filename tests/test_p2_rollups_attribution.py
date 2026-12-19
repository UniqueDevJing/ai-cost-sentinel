"""P2 测试：usage/cost 分桶+pricing_version、归因扩展、daily_rollups+
保留期、多阈值告警与预计耗尽。"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import pytest_asyncio

PROXY_DIR = Path(__file__).resolve().parent.parent / "sentinel-proxy"
if str(PROXY_DIR) not in sys.path:
    sys.path.insert(0, str(PROXY_DIR))

import config
from alerter import budget as alerter
from proxy.forwarder import parse_attribution
from tracker import db as tracker_db

UTC = timezone.utc  # noqa: UP017 - CI 含 3.10


@pytest_asyncio.fixture
async def temp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(tracker_db, "DB_PATH", tmp_path / "test.db")
    tracker_db._pool = None
    await tracker_db.init_db()
    yield
    if tracker_db._pool is not None:
        await tracker_db._pool.close()
        tracker_db._pool = None


async def _backdate(request_id: str, days_ago: int):
    db = await tracker_db.get_db()
    ts = (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")
    await db.execute("UPDATE calls SET created_at=? WHERE request_id=?", (ts, request_id))
    await db.commit()


# ---------- 分桶 + pricing_version ----------

def test_cost_breakdown_buckets_sum_to_total():
    b = config.calculate_cost_breakdown("gpt-4o", 1_000_000, 500_000, 400_000, 100_000)
    assert b["priced"] is True
    assert b["total_micros"] == (
        b["uncached_input"] + b["cached_input"] + b["cache_creation"] + b["output"]
    )
    assert b["cached_input"] < b["uncached_input"]  # 缓存折扣生效
    assert b["pricing_version"] == config.pricing_version()
    assert config.calculate_cost_micros(
        "gpt-4o", 1_000_000, 500_000, 400_000, 100_000
    ) == b["total_micros"]


def test_cost_breakdown_unpriced_is_explicit():
    b = config.calculate_cost_breakdown("no-such-model-xyz", 1000, 1000)
    assert b["priced"] is False
    assert b["total_micros"] == 0


@pytest.mark.asyncio
async def test_log_call_double_writes_buckets_and_version(temp_db):
    breakdown = config.calculate_cost_breakdown("gpt-4o", 1000, 500, 200, 0)
    await tracker_db.log_call(
        project="p", model="gpt-4o", endpoint="/chat/completions",
        input_tokens=1000, output_tokens=500, cached_tokens=200,
        cost_micros=breakdown["total_micros"], cost_breakdown=breakdown,
        pricing_version=breakdown["pricing_version"], request_id="r1",
        user_id="alice", tags=["team-a", "prod"], trace_id="trace-1",
        properties={"env": "prod", "n": 3},
    )
    rows = await tracker_db.get_recent_calls(10, "p")
    assert len(rows) == 1
    row = rows[0]
    # 旧列仍在（双写过渡，旧查询不破）
    assert row["input_tokens"] == 1000 and row["cost_micros"] == breakdown["total_micros"]
    assert row["usage"]["cached_tokens"] == 200
    assert row["cost_breakdown"]["total_micros"] == breakdown["total_micros"]
    assert row["pricing_version"] == config.pricing_version()
    assert row["user_id"] == "alice" and row["tags"] == ["team-a", "prod"]
    assert row["trace_id"] == "trace-1" and row["properties"]["env"] == "prod"


# ---------- 归因解析与聚合 ----------

def test_parse_attribution_limits():
    a = parse_attribution({
        "x-sentinel-user": "u" * 200,
        "x-sentinel-tags": ",".join(f"t{i}" for i in range(12)) + ",t0",
        "x-sentinel-trace-id": "abc",
        "x-sentinel-properties": json.dumps(
            {"ok": "v" * 100, "num": 1, "nested": {"x": 1},
             "bad key!": "drop", **{f"k{i}": i for i in range(10)}}
        ),
    })
    assert len(a["user_id"]) == 128
    assert len(a["tags"]) == 8 and a["tags"][0] == "t0"
    assert a["trace_id"] == "abc"
    assert len(a["properties"]) <= 8
    assert a["properties"]["ok"] == "v" * 64
    assert "nested" not in a["properties"] and "bad key!" not in a["properties"]


def test_parse_attribution_invalid_json_dropped_not_raised():
    a = parse_attribution({"x-sentinel-properties": "{not json"})
    assert a["properties"] == {}


@pytest.mark.asyncio
async def test_attribution_stats_by_user_and_tag(temp_db):
    for rid, user, tags, cost in (
        ("r1", "alice", ["prod"], 300), ("r2", "alice", ["prod", "eu"], 200),
        ("r3", "bob", ["dev"], 100),
    ):
        await tracker_db.log_call(
            project="p", model="gpt-4o", endpoint="/x", cost_micros=cost,
            request_id=rid, user_id=user, tags=tags,
        )
    by_user = await tracker_db.get_attribution_stats("p", 30, "user")
    assert [(r["key"], r["cost_micros"]) for r in by_user] == [("alice", 500), ("bob", 100)]
    by_tag = await tracker_db.get_attribution_stats("p", 30, "tag")
    assert {r["key"]: r["cost_micros"] for r in by_tag} == {
        "prod": 500, "eu": 200, "dev": 100,
    }
    with pytest.raises(ValueError):
        await tracker_db.get_attribution_stats("p", 30, "nope")


# ---------- rollups + 保留期 ----------

@pytest.mark.asyncio
async def test_rollups_idempotent_and_retention_preserves_aggregate(temp_db):
    await tracker_db.log_call(
        project="p", model="gpt-4o", endpoint="/x", input_tokens=100,
        output_tokens=50, cost_micros=1000, request_id="old1",
    )
    await _backdate("old1", 40)
    await tracker_db.log_call(
        project="p", model="gpt-4o", endpoint="/x", input_tokens=10,
        output_tokens=5, cost_micros=100, request_id="new1",
    )
    assert await tracker_db.build_daily_rollups() == 2
    first = await tracker_db.get_rollups("p", 90)
    assert await tracker_db.build_daily_rollups() == 2  # 重跑幂等
    assert await tracker_db.get_rollups("p", 90) == first
    assert sum(r["cost_micros"] for r in first) == 1100

    deleted = await tracker_db.apply_retention(30)
    assert deleted == 1
    remaining = await tracker_db.get_recent_calls(10, "p")
    assert [r["request_id"] for r in remaining] == ["new1"]
    # 聚合不丢：rollup 仍含 40 天前那天，重建也不会清掉
    await tracker_db.build_daily_rollups()
    rollups = await tracker_db.get_rollups("p", 90)
    assert sum(r["cost_micros"] for r in rollups) == 1100
    # 保留期 0 = 不删
    assert await tracker_db.apply_retention(0) == 0


# ---------- 多阈值告警 + 预计耗尽 ----------

def test_alert_threshold_parsing(monkeypatch):
    assert config._parse_alert_thresholds("80,50,80,100") == (50, 80, 100)
    assert config._parse_alert_thresholds("bogus") == (50, 80, 100)
    assert config._parse_alert_thresholds("") == (50, 80, 100)
    assert config._parse_alert_thresholds("0") == (50, 80, 100)


@pytest.mark.asyncio
async def test_multi_threshold_alert_highest_only_and_dedup(temp_db, monkeypatch):
    await tracker_db.setup_budget("p", daily=10.0, monthly=100.0)
    await tracker_db.log_call(
        project="p", model="gpt-4o", endpoint="/x",
        cost_micros=8_500_000, request_id="r1",  # 日预算 85%
    )
    monkeypatch.setattr(config, "WEBHOOK_URL", "")
    messages = await alerter.check_and_alert("p")
    daily_msgs = [m for m in messages if "日预算" in m]
    assert len(daily_msgs) == 1 and "85%" in daily_msgs[0] and "阈值 80%" in daily_msgs[0]


@pytest.mark.asyncio
async def test_forecast_unknown_when_insufficient_data(temp_db):
    await tracker_db.setup_budget("p", daily=0, monthly=100.0)
    await tracker_db.log_call(
        project="p", model="gpt-4o", endpoint="/x",
        cost_micros=1_000_000, request_id="r1",
    )
    f = await tracker_db.forecast_exhaustion("p")
    assert f["status"] == "unknown" and "eta_date" not in f


@pytest.mark.asyncio
async def test_forecast_eta_with_enough_days(temp_db):
    await tracker_db.setup_budget("p", daily=0, monthly=10.0)
    for i, days_ago in enumerate((3, 2, 1, 0)):
        await tracker_db.log_call(
            project="p", model="gpt-4o", endpoint="/x",
            cost_micros=1_000_000, request_id=f"r{i}",
        )
        if days_ago:
            await _backdate(f"r{i}", days_ago)
    f = await tracker_db.forecast_exhaustion("p")
    assert f["status"] == "ok"
    assert f["active_days"] >= 3
    assert f["days_left"] == pytest.approx(6.0, abs=1.5)
    assert len(f["eta_date"]) == 10
