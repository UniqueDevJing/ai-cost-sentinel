"""SQLite 异步操作"""

from __future__ import annotations

import json
import math
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiosqlite
import config

# DB_PATH 环境变量可覆盖（Docker 下指向数据卷 /data/sentinel.db，
# 不再把整个 /app 代码目录做成持久卷）；默认仍为 sentinel-proxy/sentinel.db
DB_PATH = Path(os.getenv("DB_PATH") or Path(__file__).parent.parent / "sentinel.db")
UTC = timezone.utc  # datetime.UTC 需 3.11+，CI 含 3.10 故用别名
MICROS = 1_000_000  # 1 USD = 1_000_000 micro-USD
_pool = None


async def get_db():
    global _pool
    if _pool is None:
        Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
        _pool = await aiosqlite.connect(DB_PATH)
        _pool.row_factory = aiosqlite.Row
        await _pool.execute("PRAGMA journal_mode=WAL")
    return _pool


async def _table_columns(db, table: str) -> set[str]:
    cur = await db.execute(f"PRAGMA table_info({table})")
    return {row[1] for row in await cur.fetchall()}


async def init_db():
    db = await get_db()
    await db.execute("""
        CREATE TABLE IF NOT EXISTS calls (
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
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS daily_rollups (
            day TEXT NOT NULL,
            project TEXT NOT NULL,
            model TEXT NOT NULL,
            call_count INTEGER NOT NULL DEFAULT 0,
            input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            cached_tokens INTEGER NOT NULL DEFAULT 0,
            cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
            cost_micros INTEGER NOT NULL DEFAULT 0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (day, project, model)
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS budgets (
            project TEXT PRIMARY KEY,
            daily_limit REAL NOT NULL DEFAULT 5.0,
            monthly_limit REAL NOT NULL DEFAULT 50.0,
            daily_limit_micros INTEGER NOT NULL DEFAULT 0,
            monthly_limit_micros INTEGER NOT NULL DEFAULT 0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS budget_reservations (
            id TEXT PRIMARY KEY,
            project TEXT NOT NULL,
            amount_micros INTEGER NOT NULL DEFAULT 0,
            actual_micros INTEGER,
            status TEXT NOT NULL DEFAULT 'reserved',
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_reservations_project "
        "ON budget_reservations(project, status, expires_at)"
    )
    await _migrate(db)
    await db.execute("CREATE INDEX IF NOT EXISTS idx_calls_project ON calls(project)")
    await db.execute("CREATE INDEX IF NOT EXISTS idx_calls_created ON calls(created_at)")
    await db.execute("CREATE INDEX IF NOT EXISTS idx_calls_model ON calls(model)")
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_calls_project_created ON calls(project, created_at)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_calls_project_model_created "
        "ON calls(project, model, created_at)"
    )
    await db.execute("CREATE INDEX IF NOT EXISTS idx_calls_trace ON calls(trace_id)")
    await db.commit()


async def _migrate(db):
    """轻量迁移：为已有库补齐整数金额列并回填，不删库、不丢数据。"""
    calls_cols = await _table_columns(db, "calls")
    if "cost_micros" not in calls_cols:
        await db.execute("ALTER TABLE calls ADD COLUMN cost_micros INTEGER NOT NULL DEFAULT 0")
        await db.execute(
            "UPDATE calls SET cost_micros = CAST(ROUND(COALESCE(cost_usd, 0) * 1000000) AS INTEGER)"
        )
    if "usage_source" not in calls_cols:
        await db.execute("ALTER TABLE calls ADD COLUMN usage_source TEXT NOT NULL DEFAULT ''")
    if "cached_tokens" not in calls_cols:
        await db.execute("ALTER TABLE calls ADD COLUMN cached_tokens INTEGER NOT NULL DEFAULT 0")
    if "cache_creation_tokens" not in calls_cols:
        await db.execute(
            "ALTER TABLE calls ADD COLUMN cache_creation_tokens INTEGER NOT NULL DEFAULT 0"
        )
    if "ttft_ms" not in calls_cols:
        await db.execute("ALTER TABLE calls ADD COLUMN ttft_ms INTEGER NOT NULL DEFAULT 0")
    if "feature" not in calls_cols:
        await db.execute("ALTER TABLE calls ADD COLUMN feature TEXT NOT NULL DEFAULT ''")
    if "session_id" not in calls_cols:
        await db.execute("ALTER TABLE calls ADD COLUMN session_id TEXT NOT NULL DEFAULT ''")
    for col, default in (
        ("usage_json", "'{}'"), ("cost_json", "'{}'"), ("pricing_version", "''"),
        ("user_id", "''"), ("tags_json", "'[]'"), ("trace_id", "''"),
        ("properties_json", "'{}'"),
    ):
        if col not in calls_cols:
            await db.execute(
                f"ALTER TABLE calls ADD COLUMN {col} TEXT NOT NULL DEFAULT {default}"
            )

    budget_cols = await _table_columns(db, "budgets")
    if "daily_limit_micros" not in budget_cols:
        await db.execute("ALTER TABLE budgets ADD COLUMN daily_limit_micros INTEGER NOT NULL DEFAULT 0")
        await db.execute(
            "UPDATE budgets SET daily_limit_micros = CAST(ROUND(COALESCE(daily_limit, 0) * 1000000) AS INTEGER)"
        )
    if "monthly_limit_micros" not in budget_cols:
        await db.execute("ALTER TABLE budgets ADD COLUMN monthly_limit_micros INTEGER NOT NULL DEFAULT 0")
        await db.execute(
            "UPDATE budgets SET monthly_limit_micros = CAST(ROUND(COALESCE(monthly_limit, 0) * 1000000) AS INTEGER)"
        )

    # 记账幂等：request_id 部分唯一索引。建索引前先清理历史重复
    # （同一非空 request_id 只保留最小 id 一行），空 request_id 不受约束。
    await db.execute(
        """DELETE FROM calls
           WHERE request_id <> ''
             AND id NOT IN (
                 SELECT MIN(id) FROM calls WHERE request_id <> '' GROUP BY request_id
             )"""
    )
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_calls_request_id_unique "
        "ON calls(request_id) WHERE request_id <> ''"
    )


async def log_call(**kw):
    db = await get_db()
    micros = kw.get("cost_micros")
    if micros is None:
        # 兼容旧调用方式（浮点 USD）
        micros = int(round(float(kw.get("cost_usd", 0.0)) * MICROS))
    micros = int(micros)
    # 双写过渡：旧列保留（旧查询不破），同时写 usage/cost 分桶 JSON 与
    # pricing_version 固化；调用方未给分桶时按 token 列合成 usage 分桶。
    usage = kw.get("usage") or {
        "input_tokens": int(kw.get("input_tokens", 0) or 0),
        "output_tokens": int(kw.get("output_tokens", 0) or 0),
        "cached_tokens": int(kw.get("cached_tokens", 0) or 0),
        "cache_creation_tokens": int(kw.get("cache_creation_tokens", 0) or 0),
    }
    cost = kw.get("cost_breakdown") or {"total_micros": micros}
    # INSERT OR IGNORE + request_id 唯一索引：重复记账（重试/重启重放）直接折叠
    await db.execute(
        """INSERT OR IGNORE INTO calls
           (request_id, project, model, endpoint, input_tokens, output_tokens, cached_tokens,
            cache_creation_tokens,
            cost_usd, cost_micros, usage_source, latency_ms, ttft_ms, feature, session_id,
            status_code, error_msg, usage_json, cost_json, pricing_version,
            user_id, tags_json, trace_id, properties_json)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            kw.get("request_id", ""),
            kw.get("project", "default"),
            kw.get("model", "unknown"),
            kw.get("endpoint", ""),
            kw.get("input_tokens", 0),
            kw.get("output_tokens", 0),
            kw.get("cached_tokens", 0),
            kw.get("cache_creation_tokens", 0),
            micros / MICROS,
            micros,
            kw.get("usage_source", ""),
            kw.get("latency_ms", 0),
            kw.get("ttft_ms", 0),
            kw.get("feature", ""),
            kw.get("session_id", ""),
            kw.get("status_code", 0),
            kw.get("error_msg", ""),
            json.dumps(usage, ensure_ascii=False),
            json.dumps(cost, ensure_ascii=False),
            str(kw.get("pricing_version") or cost.get("pricing_version") or ""),
            str(kw.get("user_id", "") or "")[:128],
            json.dumps(list(kw.get("tags") or [])[:8], ensure_ascii=False),
            str(kw.get("trace_id", "") or "")[:128],
            json.dumps(dict(kw.get("properties") or {}), ensure_ascii=False),
        ),
    )
    await db.commit()


async def get_stats(project: str, days: int = 30):
    db = await get_db()
    cur = await db.execute(
        """SELECT model, COUNT(*) as call_count, SUM(input_tokens) as total_input,
                  SUM(output_tokens) as total_output, SUM(cost_micros) as total_cost_micros,
                  AVG(latency_ms) as avg_latency
           FROM calls
           WHERE project=? AND created_at >= datetime('now','-'||?||' days')
           GROUP BY model ORDER BY total_cost_micros DESC""",
        (project, days),
    )
    by_model = []
    for r in await cur.fetchall():
        d = dict(r)
        d["total_cost_micros"] = int(d.get("total_cost_micros") or 0)
        d["total_cost"] = d["total_cost_micros"] / MICROS
        by_model.append(d)

    cur = await db.execute(
        """SELECT created_at, cost_micros FROM calls
           WHERE project=? AND created_at >= datetime('now','-'||?||' days')""",
        (project, days),
    )
    tz = config.get_timezone()
    by_day_map: dict[str, dict] = {}
    for r in await cur.fetchall():
        try:
            ts = datetime.strptime(str(r["created_at"]), "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=UTC
            )
            day = ts.astimezone(tz).strftime("%Y-%m-%d")
        except ValueError:
            day = str(r["created_at"])[:10]
        bucket = by_day_map.setdefault(day, {"day": day, "daily_cost_micros": 0, "call_count": 0})
        bucket["daily_cost_micros"] += int(r["cost_micros"] or 0)
        bucket["call_count"] += 1
    by_day = []
    for day in sorted(by_day_map):
        d = by_day_map[day]
        d["daily_cost"] = d["daily_cost_micros"] / MICROS
        by_day.append(d)

    total_micros = sum(r["total_cost_micros"] for r in by_model)
    return {
        "by_model": by_model,
        "by_day": by_day,
        "total_calls": sum(r["call_count"] for r in by_model),
        "total_cost_micros": total_micros,
        "total_cost": total_micros / MICROS,
    }


async def get_recent_calls(limit: int = 50, project: str = None):
    db = await get_db()
    q = """SELECT id, request_id, project, model, endpoint, input_tokens,
                  output_tokens, cached_tokens, cache_creation_tokens, cost_usd, cost_micros, usage_source,
                  latency_ms, ttft_ms, feature, session_id, status_code, error_msg, created_at,
                  usage_json, cost_json, pricing_version, user_id, tags_json, trace_id,
                  properties_json
           FROM calls"""
    params = []
    if project:
        q += " WHERE project=?"
        params.append(project)
    q += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    cur = await db.execute(q, params)
    rows = []
    for r in await cur.fetchall():
        d = dict(r)
        for src, dst, fallback in (
            ("usage_json", "usage", {}), ("cost_json", "cost_breakdown", {}),
            ("tags_json", "tags", []), ("properties_json", "properties", {}),
        ):
            try:
                d[dst] = json.loads(d.pop(src) or "")
            except (ValueError, TypeError):
                d[dst] = fallback
        rows.append(d)
    return rows


async def setup_budget(project: str, daily: float, monthly: float):
    daily, monthly = float(daily), float(monthly)
    for name, val in (("daily", daily), ("monthly", monthly)):
        if not math.isfinite(val) or val < 0:
            raise ValueError(f"预算 {name} 必须是非负有限数，收到 {val!r}（0 表示该维度不限）")
    if daily > 0 and monthly > 0 and daily > monthly:
        raise ValueError(f"日预算 {daily} 不能大于月预算 {monthly}")
    db = await get_db()
    daily_micros = int(round(float(daily) * MICROS))
    monthly_micros = int(round(float(monthly) * MICROS))
    await db.execute(
        """INSERT INTO budgets (project, daily_limit, monthly_limit,
                                daily_limit_micros, monthly_limit_micros, updated_at)
           VALUES (?,?,?,?,?,CURRENT_TIMESTAMP)
           ON CONFLICT(project) DO UPDATE SET
             daily_limit=excluded.daily_limit,
             monthly_limit=excluded.monthly_limit,
             daily_limit_micros=excluded.daily_limit_micros,
             monthly_limit_micros=excluded.monthly_limit_micros,
             updated_at=CURRENT_TIMESTAMP""",
        (project, daily_micros / MICROS, monthly_micros / MICROS, daily_micros, monthly_micros),
    )
    await db.commit()


async def get_budget(project: str):
    db = await get_db()
    cur = await db.execute("SELECT * FROM budgets WHERE project=?", (project,))
    row = await cur.fetchone()
    if row is None:
        return {
            "project": project,
            "daily_limit": 5.0,
            "monthly_limit": 50.0,
            "daily_limit_micros": 5 * MICROS,
            "monthly_limit_micros": 50 * MICROS,
        }
    d = dict(row)
    d["daily_limit_micros"] = int(d.get("daily_limit_micros") or round(float(d["daily_limit"]) * MICROS))
    d["monthly_limit_micros"] = int(d.get("monthly_limit_micros") or round(float(d["monthly_limit"]) * MICROS))
    d["daily_limit"] = d["daily_limit_micros"] / MICROS
    d["monthly_limit"] = d["monthly_limit_micros"] / MICROS
    return d


def _period_bounds_utc(period: str, now: datetime | None = None) -> tuple[str, str]:
    """按 SENTINEL_TIMEZONE 计算当日/当月的 [start, end) 并换算为 UTC 字符串。

    created_at 以 UTC 存储（SQLite CURRENT_TIMESTAMP），聚合必须先把本地
    划界换算到 UTC，否则切日时刻与用户时区错位。
    """
    tz = config.get_timezone()
    local_now = (now or datetime.now(UTC)).astimezone(tz)
    if period == "day":
        start_local = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        end_local = start_local + timedelta(days=1)
    elif period == "month":
        start_local = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if start_local.month == 12:
            end_local = start_local.replace(year=start_local.year + 1, month=1)
        else:
            end_local = start_local.replace(month=start_local.month + 1)
    else:
        raise ValueError(f"未知 period: {period!r}")
    fmt = "%Y-%m-%d %H:%M:%S"
    return (
        start_local.astimezone(UTC).strftime(fmt),
        end_local.astimezone(UTC).strftime(fmt),
    )


async def _period_cost_micros(db, project: str, period: str) -> int:
    start, end = _period_bounds_utc(period)
    cur = await db.execute(
        "SELECT COALESCE(SUM(cost_micros),0) as t FROM calls "
        "WHERE project=? AND created_at>=? AND created_at<?",
        (project, start, end),
    )
    return int((await cur.fetchone())["t"])


async def get_daily_cost_micros(project: str) -> int:
    return await _period_cost_micros(await get_db(), project, "day")


async def get_monthly_cost_micros(project: str) -> int:
    return await _period_cost_micros(await get_db(), project, "month")


async def get_daily_cost(project: str) -> float:
    """向后兼容：返回 USD 浮点数。"""
    return await get_daily_cost_micros(project) / MICROS


async def get_monthly_cost(project: str) -> float:
    """向后兼容：返回 USD 浮点数。"""
    return await get_monthly_cost_micros(project) / MICROS


async def export_csv(project: str, days: int = 30) -> str:
    import csv
    import io

    db = await get_db()
    cur = await db.execute(
        """SELECT id, request_id, project, model, endpoint, input_tokens,
                  output_tokens, cost_micros, usage_source, latency_ms, status_code,
                  error_msg, created_at
           FROM calls
           WHERE project=? AND created_at >= datetime('now','-'||?||' days')
           ORDER BY id DESC""",
        (project, days),
    )
    rows = await cur.fetchall()
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow([
        "ID", "Request ID", "Project", "Model", "Endpoint",
        "Input Tokens", "Output Tokens", "Cost (USD)", "Usage Source",
        "Latency (ms)", "Status Code", "Error", "Created At",
    ])
    for r in rows:
        w.writerow([
            r["id"], r["request_id"], r["project"], r["model"], r["endpoint"],
            r["input_tokens"], r["output_tokens"], f"{int(r['cost_micros'] or 0) / MICROS:.6f}",
            r["usage_source"], r["latency_ms"], r["status_code"], r["error_msg"],
            r["created_at"],
        ])
    return out.getvalue()


# ============================================================
# 预算预留 reserve → commit/release（仅 reject 模式使用）
# ============================================================
# 旧 reject 只在请求前查已落账成本，并发请求会同时通过检查再一起超支。
# 预留把「估算金额」先占额：同一 SQLite 事务内清理过期预留、汇总
# 已落账 + 活跃预留、判断并插入，BEGIN IMMEDIATE 串行化写事务，
# 并发下超支被估算误差有界（实际成本仍以 log_call 落账为准）。

async def _reservation_conn():
    """预留专用连接：独立事务边界，避免与共享连接的其它语句交错。"""
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(DB_PATH, timeout=10.0)
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA journal_mode=WAL")
    await conn.execute("PRAGMA busy_timeout=10000")
    return conn


async def reserve_budget(project: str, amount_micros: int) -> dict:
    """尝试预留 amount_micros。返回 {ok, reservation_id?, scope?, ...水位}。

    拒绝条件（limit>0 的维度）：已落账+活跃预留 >= limit，或加上本次
    预留后 > limit。amount=0（缺价/无 body）时只做已超限检查。
    """
    amount = max(0, int(amount_micros))
    now = time.time()
    conn = await _reservation_conn()
    try:
        await conn.execute("BEGIN IMMEDIATE")
        await conn.execute(
            "UPDATE budget_reservations SET status='expired' "
            "WHERE status='reserved' AND expires_at<?",
            (now,),
        )
        cur = await conn.execute("SELECT * FROM budgets WHERE project=?", (project,))
        row = await cur.fetchone()
        if row is None:
            daily_limit, monthly_limit = 5 * MICROS, 50 * MICROS
        else:
            daily_limit = int(row["daily_limit_micros"] or round(float(row["daily_limit"]) * MICROS))
            monthly_limit = int(
                row["monthly_limit_micros"] or round(float(row["monthly_limit"]) * MICROS)
            )
        cur = await conn.execute(
            "SELECT COALESCE(SUM(amount_micros),0) as t FROM budget_reservations "
            "WHERE project=? AND status='reserved' AND expires_at>=?",
            (project, now),
        )
        reserved = int((await cur.fetchone())["t"])
        daily = await _period_cost_micros(conn, project, "day")
        monthly = await _period_cost_micros(conn, project, "month")
        for scope, spent, limit in (
            ("daily", daily, daily_limit),
            ("monthly", monthly, monthly_limit),
        ):
            if limit > 0 and (spent + reserved >= limit or spent + reserved + amount > limit):
                await conn.rollback()
                return {
                    "ok": False,
                    "scope": scope,
                    "spent_micros": spent,
                    "reserved_micros": reserved,
                    "limit_micros": limit,
                    "amount_micros": amount,
                }
        reservation_id = str(uuid.uuid4())
        await conn.execute(
            "INSERT INTO budget_reservations "
            "(id, project, amount_micros, status, created_at, expires_at) "
            "VALUES (?,?,?,'reserved',?,?)",
            (reservation_id, project, amount, now, now + config.RESERVATION_TTL),
        )
        await conn.commit()
        return {
            "ok": True,
            "reservation_id": reservation_id,
            "amount_micros": amount,
            "daily_spent_micros": daily,
            "monthly_spent_micros": monthly,
            "reserved_micros": reserved,
        }
    finally:
        await conn.close()


async def commit_reservation(reservation_id: str, actual_micros: int) -> None:
    """请求成功落账后提交预留（占额释放，实际成本已计入 calls）。"""
    if not reservation_id:
        return
    conn = await _reservation_conn()
    try:
        await conn.execute(
            "UPDATE budget_reservations SET status='committed', actual_micros=? "
            "WHERE id=? AND status='reserved'",
            (int(actual_micros), reservation_id),
        )
        await conn.commit()
    finally:
        await conn.close()


async def release_reservation(reservation_id: str) -> None:
    """请求失败/未产生费用时释放预留占额。"""
    if not reservation_id:
        return
    conn = await _reservation_conn()
    try:
        await conn.execute(
            "UPDATE budget_reservations SET status='released' "
            "WHERE id=? AND status='reserved'",
            (reservation_id,),
        )
        await conn.commit()
    finally:
        await conn.close()


async def get_active_reserved_micros(project: str) -> int:
    conn = await _reservation_conn()
    try:
        cur = await conn.execute(
            "SELECT COALESCE(SUM(amount_micros),0) as t FROM budget_reservations "
            "WHERE project=? AND status='reserved' AND expires_at>=?",
            (project, time.time()),
        )
        return int((await cur.fetchone())["t"])
    finally:
        await conn.close()


# ============================================================
# P2：daily_rollups + 保留期 + 归因聚合 + 预计耗尽
# ============================================================

def _local_day(created_at: str) -> str:
    try:
        ts = datetime.strptime(str(created_at), "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
        return ts.astimezone(config.get_timezone()).strftime("%Y-%m-%d")
    except ValueError:
        return str(created_at)[:10]


async def build_daily_rollups() -> int:
    """按本地日×project×model 重算 rollup（幂等可重跑）。

    只替换 calls 中仍存在的组合；已被保留期清理的日期不在 calls 中，
    其 rollup 原样保留，不会被重算清掉。
    """
    db = await get_db()
    cur = await db.execute(
        "SELECT project, model, created_at, input_tokens, output_tokens, "
        "cached_tokens, cache_creation_tokens, cost_micros FROM calls"
    )
    agg: dict[tuple, dict] = {}
    for r in await cur.fetchall():
        key = (_local_day(r["created_at"]), r["project"], r["model"])
        b = agg.setdefault(key, {"call_count": 0, "input_tokens": 0, "output_tokens": 0,
                                     "cached_tokens": 0, "cache_creation_tokens": 0,
                                     "cost_micros": 0})
        b["call_count"] += 1
        for col in ("input_tokens", "output_tokens", "cached_tokens",
                    "cache_creation_tokens", "cost_micros"):
            b[col] += int(r[col] or 0)
    for (day, project, model), b in agg.items():
        await db.execute(
            """INSERT INTO daily_rollups
               (day, project, model, call_count, input_tokens, output_tokens,
                cached_tokens, cache_creation_tokens, cost_micros, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
               ON CONFLICT(day, project, model) DO UPDATE SET
                 call_count=excluded.call_count, input_tokens=excluded.input_tokens,
                 output_tokens=excluded.output_tokens, cached_tokens=excluded.cached_tokens,
                 cache_creation_tokens=excluded.cache_creation_tokens,
                 cost_micros=excluded.cost_micros, updated_at=CURRENT_TIMESTAMP""",
            (day, project, model, b["call_count"], b["input_tokens"], b["output_tokens"],
             b["cached_tokens"], b["cache_creation_tokens"], b["cost_micros"]),
        )
    await db.commit()
    return len(agg)


async def get_rollups(project: str, days: int = 30) -> list[dict]:
    db = await get_db()
    tz = config.get_timezone()
    start_day = (datetime.now(UTC).astimezone(tz) - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    cur = await db.execute(
        "SELECT day, model, call_count, input_tokens, output_tokens, cached_tokens, "
        "cache_creation_tokens, cost_micros FROM daily_rollups "
        "WHERE project=? AND day>=? ORDER BY day, cost_micros DESC",
        (project, start_day),
    )
    out = []
    for r in await cur.fetchall():
        d = dict(r)
        d["cost"] = int(d["cost_micros"] or 0) / MICROS
        out.append(d)
    return out


async def apply_retention(retention_days: int | None = None) -> int:
    """删除超期原始 calls（先建 rollup 保聚合）。0/负 = 不删，返回删除行数。"""
    days = config.RETENTION_DAYS if retention_days is None else int(retention_days)
    if days <= 0:
        return 0
    await build_daily_rollups()
    tz = config.get_timezone()
    cutoff_local = (datetime.now(UTC).astimezone(tz) - timedelta(days=days)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    cutoff_utc = cutoff_local.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
    db = await get_db()
    cur = await db.execute("DELETE FROM calls WHERE created_at<?", (cutoff_utc,))
    await db.commit()
    return cur.rowcount or 0


_ATTRIBUTION_DIMS = {"user": "user_id", "feature": "feature",
                     "session": "session_id", "trace": "trace_id"}


async def get_attribution_stats(project: str, days: int = 30,
                                dimension: str = "user") -> list[dict]:
    """按归因维度聚合 calls/cost；dimension=tag 时按 tags_json 展开。"""
    db = await get_db()
    since = f"datetime('now','-{int(days)} days')"
    if dimension == "tag":
        cur = await db.execute(
            f"""SELECT je.value AS key, COUNT(*) AS call_count,
                       COALESCE(SUM(c.cost_micros),0) AS cost_micros
                FROM calls c, json_each(c.tags_json) je
                WHERE c.project=? AND c.created_at>={since}
                GROUP BY je.value ORDER BY cost_micros DESC LIMIT 100""",
            (project,),
        )
    else:
        col = _ATTRIBUTION_DIMS.get(dimension)
        if col is None:
            raise ValueError(f"未知归因维度: {dimension!r}（user/feature/session/trace/tag）")
        cur = await db.execute(
            f"""SELECT {col} AS key, COUNT(*) AS call_count,
                       COALESCE(SUM(cost_micros),0) AS cost_micros,
                       COALESCE(SUM(input_tokens),0) AS input_tokens,
                       COALESCE(SUM(output_tokens),0) AS output_tokens
                FROM calls WHERE project=? AND created_at>={since} AND {col}<>''
                GROUP BY {col} ORDER BY cost_micros DESC LIMIT 100""",
            (project,),
        )
    out = []
    for r in await cur.fetchall():
        d = dict(r)
        d["cost_micros"] = int(d["cost_micros"] or 0)
        d["cost"] = d["cost_micros"] / MICROS
        out.append(d)
    return out


async def forecast_exhaustion(project: str, lookback_days: int = 7) -> dict:
    """按近 lookback 天日均成本推算月预算耗尽日期。

    数据不足（有消费天数 <3 或日均<=0 或月预算不限）明确返回
    status=unknown，不编造日期。
    """
    budget = await get_budget(project)
    limit = int(budget["monthly_limit_micros"])
    spent = await get_monthly_cost_micros(project)
    base = {"spent_micros": spent, "limit_micros": limit,
            "lookback_days": lookback_days}
    if limit <= 0:
        return {**base, "status": "unknown", "reason": "monthly budget unlimited"}
    if spent >= limit:
        return {**base, "status": "exhausted", "days_left": 0}
    db = await get_db()
    cur = await db.execute(
        "SELECT created_at, cost_micros FROM calls WHERE project=? "
        "AND created_at>=datetime('now',?)",
        (project, f"-{int(lookback_days)} days"),
    )
    by_day: dict[str, int] = {}
    for r in await cur.fetchall():
        day = _local_day(r["created_at"])
        by_day[day] = by_day.get(day, 0) + int(r["cost_micros"] or 0)
    active = [v for v in by_day.values() if v > 0]
    if len(active) < 3:
        return {**base, "status": "unknown",
                "reason": f"insufficient data: {len(active)} active day(s) in lookback",
                "active_days": len(active)}
    daily_avg = sum(active) / len(active)
    if daily_avg <= 0:
        return {**base, "status": "unknown", "reason": "zero daily average"}
    days_left = (limit - spent) / daily_avg
    tz = config.get_timezone()
    eta = datetime.now(UTC).astimezone(tz) + timedelta(days=days_left)
    return {**base, "status": "ok", "active_days": len(active),
            "daily_avg_micros": round(daily_avg),
            "days_left": round(days_left, 1),
            "eta_date": eta.strftime("%Y-%m-%d")}
