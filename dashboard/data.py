"""Dashboard 数据访问层（纯 stdlib，便于离线测试）。"""

from __future__ import annotations

import csv
import hmac
import io
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MICROS = 1_000_000
DEFAULT_DAILY_LIMIT = 5.0
DEFAULT_MONTHLY_LIMIT = 50.0

REQUIRED_CALL_COLUMNS = {
    "id", "request_id", "project", "model", "endpoint", "input_tokens", "output_tokens",
    "cached_tokens", "cache_creation_tokens", "cost_micros", "usage_source", "latency_ms",
    "ttft_ms", "feature", "session_id", "status_code", "error_msg", "cost_json", "created_at",
}
REQUIRED_BUDGET_COLUMNS = {
    "project", "daily_limit", "monthly_limit", "daily_limit_micros", "monthly_limit_micros",
}


def get_timezone(tz_name: str | None = None):
    name = (tz_name if tz_name is not None else os.getenv("SENTINEL_TIMEZONE") or "").strip()
    name = name or "Asia/Shanghai"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc  # noqa: UP017


def verify_password(candidate: str, expected: str) -> bool:
    if not expected:
        return False
    return hmac.compare_digest((candidate or "").encode("utf-8"), expected.encode("utf-8"))


def connect_readonly(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(str(path))
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def missing_schema(conn: sqlite3.Connection) -> list[str]:
    """返回缺失的表/列描述；空列表表示当前库结构可被仪表盘读取。"""
    tables = {
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    problems: list[str] = []
    for table, required in (("calls", REQUIRED_CALL_COLUMNS), ("budgets", REQUIRED_BUDGET_COLUMNS)):
        if table not in tables:
            problems.append(f"缺少表 {table}")
            continue
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        missing = sorted(required - cols)
        if missing:
            problems.append(f"表 {table} 缺少列: {', '.join(missing)}")
    return problems


def _utc_cutoff(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=int(days))).strftime("%Y-%m-%d %H:%M:%S")


def _local_day_and_month_start_utc(tz, now: datetime | None = None) -> tuple[str, str]:
    now_utc = now or datetime.now(timezone.utc)
    local_now = now_utc.astimezone(tz)
    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = day_start.replace(day=1)
    fmt = "%Y-%m-%d %H:%M:%S"
    return (
        day_start.astimezone(timezone.utc).strftime(fmt),
        month_start.astimezone(timezone.utc).strftime(fmt),
    )


def period_bounds(tz_name: str | None = None, now: datetime | None = None) -> tuple[str, str]:
    return _local_day_and_month_start_utc(get_timezone(tz_name), now)


def budget_snapshot(conn: sqlite3.Connection, project: str, tz_name: str | None = None) -> dict:
    tz = get_timezone(tz_name)
    day_start, month_start = _local_day_and_month_start_utc(tz)
    row = conn.execute("SELECT * FROM budgets WHERE project=?", (project,)).fetchone()
    if row is None:
        daily_limit = DEFAULT_DAILY_LIMIT
        monthly_limit = DEFAULT_MONTHLY_LIMIT
        daily_limit_micros = int(daily_limit * MICROS)
        monthly_limit_micros = int(monthly_limit * MICROS)
        is_default = True
    else:
        daily_limit = float(row["daily_limit"] or 0.0)
        monthly_limit = float(row["monthly_limit"] or 0.0)
        daily_limit_micros = int(
            row["daily_limit_micros"] or round(daily_limit * MICROS)
        )
        monthly_limit_micros = int(
            row["monthly_limit_micros"] or round(monthly_limit * MICROS)
        )
        is_default = False

    daily_cost_micros = int(
        conn.execute(
            "SELECT COALESCE(SUM(cost_micros),0) FROM calls WHERE project=? AND created_at >= ?",
            (project, day_start),
        ).fetchone()[0]
    )
    monthly_cost_micros = int(
        conn.execute(
            "SELECT COALESCE(SUM(cost_micros),0) FROM calls WHERE project=? AND created_at >= ?",
            (project, month_start),
        ).fetchone()[0]
    )
    daily_pct = (
        round(daily_cost_micros / daily_limit_micros * 100, 1)
        if daily_limit_micros > 0 else 0.0
    )
    monthly_pct = (
        round(monthly_cost_micros / monthly_limit_micros * 100, 1)
        if monthly_limit_micros > 0 else 0.0
    )
    if daily_pct >= 100 or monthly_pct >= 100:
        status = "超支"
    elif daily_pct >= 80 or monthly_pct >= 80:
        status = "警告"
    else:
        status = "正常"
    return {
        "daily_limit": daily_limit,
        "monthly_limit": monthly_limit,
        "daily_limit_micros": daily_limit_micros,
        "monthly_limit_micros": monthly_limit_micros,
        "daily_cost_micros": daily_cost_micros,
        "monthly_cost_micros": monthly_cost_micros,
        "daily_cost": daily_cost_micros / MICROS,
        "monthly_cost": monthly_cost_micros / MICROS,
        "daily_pct": daily_pct,
        "monthly_pct": monthly_pct,
        "status": status,
        "is_default": is_default,
        "timezone_name": getattr(tz, "key", str(tz)),
    }


def get_overview(
    conn: sqlite3.Connection,
    project: str,
    days: int = 30,
    tz_name: str | None = None,
) -> dict:
    cutoff = _utc_cutoff(days)
    tz = get_timezone(tz_name)
    summary_row = conn.execute(
        """SELECT COUNT(*) AS calls,
                  COALESCE(SUM(cost_micros),0) AS cost_micros,
                  COUNT(DISTINCT model) AS models,
                  COALESCE(SUM(input_tokens),0) AS input_tokens,
                  COALESCE(SUM(output_tokens),0) AS output_tokens,
                  COALESCE(SUM(cached_tokens),0) AS cached_tokens,
                  COALESCE(SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END),0) AS failed_calls,
                  COALESCE(SUM(CASE WHEN usage_source = 'estimated' THEN 1 ELSE 0 END),0) AS estimated_calls,
                  AVG(CASE WHEN latency_ms > 0 THEN latency_ms END) AS avg_latency_ms
           FROM calls WHERE project=? AND created_at >= ?""",
        (project, cutoff),
    ).fetchone()
    summary = {
        "calls": int(summary_row["calls"] or 0),
        "cost_micros": int(summary_row["cost_micros"] or 0),
        "models": int(summary_row["models"] or 0),
        "input_tokens": int(summary_row["input_tokens"] or 0),
        "output_tokens": int(summary_row["output_tokens"] or 0),
        "cached_tokens": int(summary_row["cached_tokens"] or 0),
        "failed_calls": int(summary_row["failed_calls"] or 0),
        "estimated_calls": int(summary_row["estimated_calls"] or 0),
        "avg_latency_ms": round(float(summary_row["avg_latency_ms"] or 0.0), 1),
    }
    summary["cost_usd"] = summary["cost_micros"] / MICROS

    by_model_rows = conn.execute(
        """SELECT model, COUNT(*) AS calls, COALESCE(SUM(cost_micros),0) AS cost_micros,
                  COALESCE(SUM(input_tokens),0) AS input_tokens,
                  COALESCE(SUM(output_tokens),0) AS output_tokens,
                  COALESCE(SUM(cached_tokens),0) AS cached_tokens
           FROM calls WHERE project=? AND created_at >= ?
           GROUP BY model ORDER BY cost_micros DESC, calls DESC""",
        (project, cutoff),
    ).fetchall()
    by_model = []
    for row in by_model_rows:
        item = dict(row)
        item["cost_usd"] = int(item["cost_micros"] or 0) / MICROS
        by_model.append(item)

    day_rows = conn.execute(
        "SELECT created_at, cost_micros, status_code FROM calls WHERE project=? AND created_at >= ?",
        (project, cutoff),
    ).fetchall()
    by_day_map: dict[str, dict] = {}
    for row in day_rows:
        try:
            ts = datetime.strptime(str(row["created_at"]), "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc
            )
            day = ts.astimezone(tz).strftime("%Y-%m-%d")
        except (ValueError, TypeError):
            day = str(row["created_at"])[:10]
        bucket = by_day_map.setdefault(day, {"day": day, "cost_micros": 0, "calls": 0, "failed": 0})
        bucket["cost_micros"] += int(row["cost_micros"] or 0)
        bucket["calls"] += 1
        if int(row["status_code"] or 0) >= 400:
            bucket["failed"] += 1
    by_day = []
    for day in sorted(by_day_map):
        item = by_day_map[day]
        item["cost_usd"] = item["cost_micros"] / MICROS
        by_day.append(item)

    zero_rows = conn.execute(
        """SELECT model, cost_json FROM calls
           WHERE project=? AND created_at >= ? AND COALESCE(cost_micros,0)=0
             AND (COALESCE(input_tokens,0) > 0 OR COALESCE(output_tokens,0) > 0)""",
        (project, cutoff),
    ).fetchall()
    unpriced_calls = 0
    unpriced_models: set[str] = set()
    for row in zero_rows:
        try:
            cost_data = json.loads(row["cost_json"] or "{}")
        except (ValueError, TypeError):
            cost_data = {}
        if isinstance(cost_data, dict) and cost_data.get("priced") is False:
            unpriced_calls += 1
            unpriced_models.add(str(row["model"] or "unknown"))
    summary["unpriced_calls"] = unpriced_calls
    summary["unpriced_models"] = sorted(unpriced_models)

    return {
        "summary": summary,
        "by_model": by_model,
        "by_day": by_day,
        "budget": budget_snapshot(conn, project, tz_name),
    }


def get_recent_calls(
    conn: sqlite3.Connection, project: str, limit: int = 50
) -> list[dict]:
    rows = conn.execute(
        """SELECT request_id, created_at, model, endpoint, input_tokens, output_tokens,
                  cached_tokens, cost_micros, usage_source, status_code, error_msg,
                  latency_ms, ttft_ms, feature, session_id
           FROM calls WHERE project=? ORDER BY id DESC LIMIT ?""",
        (project, int(limit)),
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["cost_usd"] = int(item["cost_micros"] or 0) / MICROS
        out.append(item)
    return out


def export_calls_csv(conn: sqlite3.Connection, project: str, days: int = 30) -> str:
    cutoff = _utc_cutoff(days)
    cur = conn.execute(
        "SELECT * FROM calls WHERE project=? AND created_at >= ? ORDER BY id DESC",
        (project, cutoff),
    )
    headers = [d[0] for d in cur.description]
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(headers)
    for row in cur.fetchall():
        writer.writerow([row[h] for h in headers])
    return out.getvalue()
