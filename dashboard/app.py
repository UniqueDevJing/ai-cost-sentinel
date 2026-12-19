"""AI Cost Sentinel — Streamlit 仪表盘"""

import csv
import hmac
import io
import os
import sqlite3
from pathlib import Path

import pandas as pd
import streamlit as st

DB_PATH = Path(os.environ.get("DB_PATH", Path(__file__).parent.parent / "sentinel-proxy" / "sentinel.db"))
MICROS = 1_000_000

st.set_page_config(page_title="AI Cost Sentinel", page_icon="📊", layout="wide")
st.title("AI Cost Sentinel — 成本追踪仪表盘")

password = os.environ.get("DASHBOARD_PASSWORD", "")
if password:
    entered = st.sidebar.text_input("访问密码", type="password")
    if not hmac.compare_digest(entered, password):
        st.info("请输入访问密码后查看成本数据")
        st.stop()
else:
    st.sidebar.caption("未设置 DASHBOARD_PASSWORD；请保持仅本机/内网访问。")

st.sidebar.header("筛选")
project = st.sidebar.text_input("项目名称", "default")
days = st.sidebar.slider("统计天数", 1, 90, 30)

if not DB_PATH.exists():
    st.info(f"数据库尚未创建：{DB_PATH}。请先启动 sentinel-proxy 并发送一次调用。")
    st.stop()

conn = sqlite3.connect(str(DB_PATH), timeout=5)
conn.row_factory = sqlite3.Row


def run_query(query: str, params=()):
    try:
        return [dict(r) for r in conn.execute(query, params).fetchall()]
    except sqlite3.Error as exc:
        st.error(f"读取数据库失败：{exc}")
        st.stop()


tables = {row["name"] for row in run_query("SELECT name FROM sqlite_master WHERE type='table'")}
if not {"calls", "budgets"} <= tables:
    st.info("数据库尚未初始化完成（缺少 calls / budgets 表），请稍后刷新或检查 sentinel-proxy 启动日志。")
    st.stop()

try:
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(calls)").fetchall()}
except sqlite3.Error as exc:
    st.error(f"读取数据库结构失败：{exc}")
    st.stop()

cost_expr = "COALESCE(cost_micros, 0)" if "cost_micros" in columns else "CAST(ROUND(COALESCE(cost_usd, 0) * 1000000) AS INTEGER)"
has_usage_source = "usage_source" in columns

# Top metrics
rows = run_query(
    f"SELECT COUNT(*) as calls, COALESCE(SUM({cost_expr}),0) as cost_micros, "
    "COUNT(DISTINCT model) as models "
    "FROM calls WHERE project=? AND created_at >= datetime('now','-'||?||' days')",
    (project, days),
)
r = rows[0]
total_cost = int(r["cost_micros"] or 0) / MICROS
col1, col2, col3, col4 = st.columns(4)
col1.metric("总调用次数", r["calls"])
col2.metric("总费用", f"${total_cost:.4f}")
col3.metric("使用模型数", r["models"])

if has_usage_source:
    est_calls = run_query(
        "SELECT COUNT(*) as n FROM calls WHERE project=? AND usage_source='estimated' "
        "AND created_at >= datetime('now','-'||?||' days')",
        (project, days),
    )[0]["n"]
    zero_cost = run_query(
        f"SELECT COUNT(*) as n FROM calls WHERE project=? AND status_code < 400 AND {cost_expr}=0 "
        "AND created_at >= datetime('now','-'||?||' days')",
        (project, days),
    )[0]["n"]
    if est_calls or zero_cost:
        st.warning(f"数据口径提示：估算用量 {est_calls} 次；零成本成功调用 {zero_cost} 次（可能为缺价模型或缓存命中）。")

# Budget check
budget_row = run_query("SELECT * FROM budgets WHERE project=?", (project,))
if budget_row:
    b = budget_row[0]
    if "daily_limit_micros" in b:
        daily_limit = int(b["daily_limit_micros"] or 0) / MICROS
        monthly_limit = int(b["monthly_limit_micros"] or 0) / MICROS
    else:
        daily_limit = float(b["daily_limit"])
        monthly_limit = float(b["monthly_limit"])
else:
    daily_limit = 5.0
    monthly_limit = 50.0

daily_cost = run_query(
    f"SELECT COALESCE(SUM({cost_expr}),0) as t FROM calls WHERE project=? AND DATE(created_at)=DATE('now')",
    (project,),
)[0]["t"] / MICROS
monthly_cost = run_query(
    f"SELECT COALESCE(SUM({cost_expr}),0) as t FROM calls WHERE project=? AND strftime('%Y-%m',created_at)=strftime('%Y-%m','now')",
    (project,),
)[0]["t"] / MICROS

daily_pct = daily_cost / daily_limit * 100 if daily_limit > 0 else 0
monthly_pct = monthly_cost / monthly_limit * 100 if monthly_limit > 0 else 0
status = "🟢 正常"
if daily_pct >= 100 or monthly_pct >= 100:
    status = "🔴 超支"
elif daily_pct >= 80 or monthly_pct >= 80:
    status = "🟡 警告"
col4.metric("预算状态", status)

# Budget gauges
st.subheader("预算使用情况")
cg1, cg2 = st.columns(2)
with cg1:
    st.caption(f"今日: ${daily_cost:.3f} / ${daily_limit:.2f}")
    st.progress(min(max(daily_pct, 0) / 100, 1.0))
with cg2:
    st.caption(f"本月: ${monthly_cost:.3f} / ${monthly_limit:.2f}")
    st.progress(min(max(monthly_pct, 0) / 100, 1.0))

# Charts
st.subheader("费用趋势")
chart_data = run_query(
    f"SELECT DATE(created_at) as day, SUM({cost_expr}) as cost_micros, COUNT(*) as calls "
    "FROM calls WHERE project=? AND created_at >= datetime('now','-'||?||' days') "
    "GROUP BY DATE(created_at) ORDER BY day",
    (project, days),
)
if chart_data:
    df_chart = pd.DataFrame(chart_data)
    df_chart["cost"] = df_chart["cost_micros"] / MICROS
    c1, c2 = st.columns(2)
    with c1:
        st.line_chart(df_chart.set_index("day")["cost"], use_container_width=True)
    with c2:
        st.bar_chart(df_chart.set_index("day")["calls"], use_container_width=True)
else:
    st.info("当前筛选条件下暂无调用数据")

# Model breakdown
st.subheader("模型成本占比")
model_data = run_query(
    f"SELECT model, SUM({cost_expr}) as cost_micros, COUNT(*) as calls "
    "FROM calls WHERE project=? AND created_at >= datetime('now','-'||?||' days') "
    "GROUP BY model ORDER BY cost_micros DESC",
    (project, days),
)
if model_data:
    df_model = pd.DataFrame(model_data)
    df_model["cost"] = df_model["cost_micros"] / MICROS
    df_model = df_model[["model", "cost", "calls"]]
    c1, c2 = st.columns(2)
    with c1:
        st.dataframe(df_model, use_container_width=True, hide_index=True)
    with c2:
        if df_model["cost"].sum() > 0:
            st.bar_chart(df_model.set_index("model")["cost"], use_container_width=True)
        else:
            st.info("当前模型均为零成本记录（可能缺价）")
else:
    st.info("当前筛选条件下暂无模型数据")

# Recent calls
st.subheader("最近调用记录")
recent_cols = "created_at, request_id, model, endpoint, input_tokens, output_tokens, cost_micros, latency_ms, status_code, error_msg"
if has_usage_source:
    recent_cols += ", usage_source"
calls = run_query(
    f"SELECT {recent_cols} FROM calls WHERE project=? ORDER BY id DESC LIMIT 50",
    (project,),
)
if calls:
    df_calls = pd.DataFrame(calls)
    df_calls["cost_usd"] = df_calls["cost_micros"] / MICROS
    st.dataframe(df_calls.drop(columns=["cost_micros"]), use_container_width=True, hide_index=True)
else:
    st.info("该项目暂无调用记录")

# Export
st.subheader("导出")
if st.button("导出 CSV"):
    export_rows = run_query(
        "SELECT * FROM calls WHERE project=? AND created_at >= datetime('now','-'||?||' days') ORDER BY id DESC",
        (project, days),
    )
    if export_rows:
        out = io.StringIO()
        w = csv.DictWriter(out, fieldnames=export_rows[0].keys())
        w.writeheader()
        w.writerows(export_rows)
        st.download_button("下载 CSV", out.getvalue(), f"sentinel_{project}_{days}d.csv", "text/csv")
    else:
        st.info("当前筛选条件下没有可导出的记录")

conn.close()
