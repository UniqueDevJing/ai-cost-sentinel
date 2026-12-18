"""SQLite 异步操作"""

from __future__ import annotations

import os
from pathlib import Path

import aiosqlite

# DB_PATH 环境变量可覆盖（Docker 下指向数据卷 /data/sentinel.db，
# 不再把整个 /app 代码目录做成持久卷）；默认仍为 sentinel-proxy/sentinel.db
DB_PATH = Path(os.getenv("DB_PATH") or Path(__file__).parent.parent / "sentinel.db")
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
            cost_usd REAL NOT NULL DEFAULT 0.0,
            cost_micros INTEGER NOT NULL DEFAULT 0,
            usage_source TEXT NOT NULL DEFAULT '',
            latency_ms INTEGER NOT NULL DEFAULT 0,
            ttft_ms INTEGER NOT NULL DEFAULT 0,
            feature TEXT NOT NULL DEFAULT '',
            session_id TEXT NOT NULL DEFAULT '',
            status_code INTEGER NOT NULL DEFAULT 0,
            error_msg TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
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
    await _migrate(db)
    await db.execute("CREATE INDEX IF NOT EXISTS idx_calls_project ON calls(project)")
    await db.execute("CREATE INDEX IF NOT EXISTS idx_calls_created ON calls(created_at)")
    await db.execute("CREATE INDEX IF NOT EXISTS idx_calls_model ON calls(model)")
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
    if "ttft_ms" not in calls_cols:
        await db.execute("ALTER TABLE calls ADD COLUMN ttft_ms INTEGER NOT NULL DEFAULT 0")
    if "feature" not in calls_cols:
        await db.execute("ALTER TABLE calls ADD COLUMN feature TEXT NOT NULL DEFAULT ''")
    if "session_id" not in calls_cols:
        await db.execute("ALTER TABLE calls ADD COLUMN session_id TEXT NOT NULL DEFAULT ''")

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
    # INSERT OR IGNORE + request_id 唯一索引：重复记账（重试/重启重放）直接折叠
    await db.execute(
        """INSERT OR IGNORE INTO calls
           (request_id, project, model, endpoint, input_tokens, output_tokens, cached_tokens,
            cost_usd, cost_micros, usage_source, latency_ms, ttft_ms, feature, session_id,
            status_code, error_msg)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            kw.get("request_id", ""),
            kw.get("project", "default"),
            kw.get("model", "unknown"),
            kw.get("endpoint", ""),
            kw.get("input_tokens", 0),
            kw.get("output_tokens", 0),
            kw.get("cached_tokens", 0),
            micros / MICROS,
            micros,
            kw.get("usage_source", ""),
            kw.get("latency_ms", 0),
            kw.get("ttft_ms", 0),
            kw.get("feature", ""),
            kw.get("session_id", ""),
            kw.get("status_code", 0),
            kw.get("error_msg", ""),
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
        """SELECT DATE(created_at) as day, SUM(cost_micros) as daily_cost_micros,
                  COUNT(*) as call_count
           FROM calls
           WHERE project=? AND created_at >= datetime('now','-'||?||' days')
           GROUP BY DATE(created_at) ORDER BY day""",
        (project, days),
    )
    by_day = []
    for r in await cur.fetchall():
        d = dict(r)
        d["daily_cost_micros"] = int(d.get("daily_cost_micros") or 0)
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
                  output_tokens, cached_tokens, cost_usd, cost_micros, usage_source,
                  latency_ms, ttft_ms, feature, session_id, status_code, error_msg, created_at
           FROM calls"""
    params = []
    if project:
        q += " WHERE project=?"
        params.append(project)
    q += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    cur = await db.execute(q, params)
    return [dict(r) for r in await cur.fetchall()]


async def setup_budget(project: str, daily: float, monthly: float):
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


async def get_daily_cost_micros(project: str) -> int:
    db = await get_db()
    cur = await db.execute(
        "SELECT COALESCE(SUM(cost_micros),0) as t FROM calls WHERE project=? AND DATE(created_at)=DATE('now')",
        (project,),
    )
    return int((await cur.fetchone())["t"])


async def get_monthly_cost_micros(project: str) -> int:
    db = await get_db()
    cur = await db.execute(
        "SELECT COALESCE(SUM(cost_micros),0) as t FROM calls WHERE project=? AND strftime('%Y-%m',created_at)=strftime('%Y-%m','now')",
        (project,),
    )
    return int((await cur.fetchone())["t"])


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
