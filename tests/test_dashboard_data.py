"""Dashboard data-layer tests (stdlib only, no Streamlit needed)."""

from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

DASHBOARD_DIR = Path(__file__).resolve().parent.parent / "dashboard"
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))

import data as dash  # noqa: E402


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE calls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id TEXT NOT NULL DEFAULT '',
            project TEXT NOT NULL DEFAULT 'default',
            model TEXT NOT NULL,
            endpoint TEXT NOT NULL,
            input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            cached_tokens INTEGER NOT NULL DEFAULT 0,
            cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
            cost_usd REAL NOT NULL DEFAULT 0.0,
            cost_micros INTEGER NOT NULL DEFAULT 0,
            usage_source TEXT NOT NULL DEFAULT '',
            latency_ms INTEGER NOT NULL DEFAULT 0,
            ttft_ms INTEGER NOT NULL DEFAULT 0,
            feature TEXT NOT NULL DEFAULT '',
            session_id TEXT NOT NULL DEFAULT '',
            status_code INTEGER NOT NULL DEFAULT 0,
            error_msg TEXT DEFAULT '',
            usage_json TEXT NOT NULL DEFAULT '{}',
            cost_json TEXT NOT NULL DEFAULT '{}',
            pricing_version TEXT NOT NULL DEFAULT '',
            user_id TEXT NOT NULL DEFAULT '',
            tags_json TEXT NOT NULL DEFAULT '[]',
            trace_id TEXT NOT NULL DEFAULT '',
            properties_json TEXT NOT NULL DEFAULT '{}',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE budgets (
            project TEXT PRIMARY KEY,
            daily_limit REAL NOT NULL DEFAULT 5.0,
            monthly_limit REAL NOT NULL DEFAULT 50.0,
            daily_limit_micros INTEGER NOT NULL DEFAULT 0,
            monthly_limit_micros INTEGER NOT NULL DEFAULT 0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "sentinel.db"
    conn = sqlite3.connect(path)
    _create_schema(conn)
    conn.close()
    return path


def _insert(conn, **kw):
    defaults = {
        "request_id": "",
        "project": "p",
        "model": "gpt-4o",
        "endpoint": "/chat/completions",
        "input_tokens": 100,
        "output_tokens": 20,
        "cost_micros": 0,
        "cost_json": "{}",
        "usage_source": "upstream",
        "latency_ms": 100,
        "ttft_ms": 50,
        "status_code": 200,
        "error_msg": "",
    }
    defaults.update(kw)
    cols = ",".join(defaults)
    marks = ",".join("?" for _ in defaults)
    conn.execute(f"INSERT INTO calls ({cols}) VALUES ({marks})", tuple(defaults.values()))
    conn.commit()


def test_connect_readonly_missing_and_readonly(db_path, tmp_path):
    with pytest.raises(FileNotFoundError):
        dash.connect_readonly(tmp_path / "missing.db")
    conn = dash.connect_readonly(db_path)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO budgets(project) VALUES ('x')")
    finally:
        conn.close()


def test_missing_schema(tmp_path):
    conn = sqlite3.connect(tmp_path / "empty.db")
    try:
        problems = dash.missing_schema(conn)
        assert any("calls" in p for p in problems)
        assert any("budgets" in p for p in problems)
    finally:
        conn.close()

    conn = sqlite3.connect(tmp_path / "partial.db")
    try:
        conn.execute("CREATE TABLE calls (id INTEGER)")
        conn.execute("CREATE TABLE budgets (project TEXT)")
        problems = dash.missing_schema(conn)
        assert any("cost_micros" in p for p in problems)
        assert any("daily_limit_micros" in p for p in problems)
    finally:
        conn.close()


def test_password_compare():
    assert dash.verify_password("secret", "secret") is True
    assert dash.verify_password("wrong", "secret") is False
    assert dash.verify_password("", "") is False


def test_period_bounds_timezone():
    now = datetime(2026, 12, 19, 17, 30, tzinfo=timezone.utc)
    day_start, month_start = dash.period_bounds("Asia/Shanghai", now=now)
    # 上海已过午夜 → 当天从 UTC 前一日 16:00 开始；12 月从 11-30 16:00 UTC 开始
    assert day_start == "2026-12-19 16:00:00"
    assert month_start == "2026-11-30 16:00:00"
    day_start_utc, _ = dash.period_bounds("UTC", now=now)
    assert day_start_utc == "2026-12-19 00:00:00"


def test_overview_aggregates_micros_errors_and_unpriced(db_path):
    conn = sqlite3.connect(db_path)
    try:
        _insert(conn, request_id="r1", model="gpt-4o", input_tokens=1000, output_tokens=500,
                cost_micros=2_500_000, usage_source="upstream", latency_ms=200)
        _insert(conn, request_id="r2", model="gpt-4o", input_tokens=100, output_tokens=50,
                cost_micros=500_000, usage_source="estimated", status_code=502,
                error_msg="upstream down", latency_ms=0)
        _insert(conn, request_id="r3", model="unknown-model", input_tokens=10,
                output_tokens=0, cost_micros=0, cost_json='{"priced": false}',
                usage_source="upstream")
        _insert(conn, request_id="r4", model="free-model", input_tokens=10,
                output_tokens=0, cost_micros=0, cost_json='{"priced": true}')
        _insert(conn, request_id="other", project="q", cost_micros=999)
    finally:
        conn.close()

    ro = dash.connect_readonly(db_path)
    try:
        overview = dash.get_overview(ro, "p", days=30)
        summary = overview["summary"]
        assert summary["calls"] == 4
        assert summary["cost_micros"] == 3_000_000
        assert summary["cost_usd"] == pytest.approx(3.0)
        assert summary["models"] == 3
        assert summary["failed_calls"] == 1
        assert summary["estimated_calls"] == 1
        assert summary["unpriced_calls"] == 1
        assert summary["unpriced_models"] == ["unknown-model"]

        models = {row["model"]: row for row in overview["by_model"]}
        assert models["gpt-4o"]["calls"] == 2
        assert models["gpt-4o"]["cost_micros"] == 3_000_000
        assert sum(day["calls"] for day in overview["by_day"]) == 4
        assert overview["budget"]["is_default"] is True
        assert overview["budget"]["daily_cost_micros"] == 3_000_000

        recent = dash.get_recent_calls(ro, "p", limit=10)
        assert recent[0]["request_id"] == "r4"
        assert recent[0]["cost_usd"] == 0.0
        assert any(r["error_msg"] == "upstream down" for r in recent)

        csv_text = dash.export_calls_csv(ro, "p", days=30)
        assert csv_text.splitlines()[0].startswith("id,request_id,project")
        assert "other" not in csv_text
        assert len(csv_text.strip().splitlines()) == 5
    finally:
        ro.close()


def test_budget_snapshot_with_explicit_budget(db_path):
    conn = sqlite3.connect(db_path)
    try:
        _insert(conn, request_id="r1", cost_micros=2_000_000)
        conn.execute(
            "INSERT INTO budgets (project, daily_limit, monthly_limit, daily_limit_micros, "
            "monthly_limit_micros) VALUES (?,?,?,?,?)",
            ("p", 1.0, 10.0, 1_000_000, 10_000_000),
        )
        conn.commit()
    finally:
        conn.close()
    ro = dash.connect_readonly(db_path)
    try:
        snap = dash.budget_snapshot(ro, "p", "UTC")
    finally:
        ro.close()
    assert snap["is_default"] is False
    assert snap["daily_cost"] == pytest.approx(2.0)
    assert snap["daily_pct"] == 200.0
    assert snap["status"] == "超支"
