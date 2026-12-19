"""AI Cost Sentinel — Streamlit 仪表盘"""

import os
import sqlite3
from pathlib import Path

import pandas as pd
import streamlit as st

from data import (
    connect_readonly,
    export_calls_csv,
    get_overview,
    get_recent_calls,
    missing_schema,
    verify_password,
)

DB_PATH = Path(
    os.environ.get("DB_PATH")
    or Path(__file__).parent.parent / "sentinel-proxy" / "sentinel.db"
)
DASHBOARD_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")

st.set_page_config(page_title="AI Cost Sentinel", page_icon="📊", layout="wide")

if DASHBOARD_PASSWORD:
    if not st.session_state.get("sentinel_authenticated"):
        st.title("AI Cost Sentinel — 访问验证")
        password = st.text_input("仪表盘访问密码", type="password")
        if st.button("登录"):
            if verify_password(password, DASHBOARD_PASSWORD):
                st.session_state["sentinel_authenticated"] = True
                st.rerun()
            else:
                st.error("密码错误，请重试")
        else:
            st.info("仪表盘已启用密码保护，请输入 DASHBOARD_PASSWORD 后继续。")
        st.stop()

st.title("AI Cost Sentinel — 成本追踪仪表盘")

if not DASHBOARD_PASSWORD:
    st.caption("未设置 DASHBOARD_PASSWORD：请仅绑定 127.0.0.1，或放到带鉴权的反向代理后。")

if not DB_PATH.is_file():
    st.info(f"数据库尚不存在：{DB_PATH}")
    st.caption("先启动 sentinel-proxy 并发送至少一次请求，数据库与数据表会自动创建。")
    st.stop()

try:
    conn = connect_readonly(DB_PATH)
except (sqlite3.Error, OSError) as exc:
    st.error(f"无法只读打开数据库 {DB_PATH}: {exc}")
    st.stop()

try:
    try:
        problems = missing_schema(conn)
    except sqlite3.Error as exc:
        st.error(f"无法读取数据库结构（文件可能损坏或不是 SQLite 库）：{exc}")
        st.stop()
    if problems:
        st.error("数据库结构不完整，无法展示数据：")
        for problem in problems:
            st.write(f"- {problem}")
        st.caption("请先启动最新版 sentinel-proxy 完成自动迁移（init_db / _migrate）。")
        st.stop()

    st.sidebar.header("筛选")
    project = st.sidebar.text_input("项目名称", "default")
    days = st.sidebar.slider("统计天数", 1, 365, 30)
    st.sidebar.caption(f"数据库：{DB_PATH}")
    if DASHBOARD_PASSWORD and st.sidebar.button("退出登录"):
        st.session_state.pop("sentinel_authenticated", None)
        st.rerun()

    try:
        overview = get_overview(conn, project, days)
        recent = get_recent_calls(conn, project, limit=50)
    except sqlite3.Error as exc:
        st.error(f"读取数据失败：{exc}")
        st.caption("可先启动/升级 sentinel-proxy 触发表结构迁移，再刷新本页。")
        st.stop()

    summary = overview["summary"]
    budget = overview["budget"]

    st.caption(f"预算与日切时区：{budget['timezone_name']}")

    col1, col2, col3, col4, col5 = st.columns(5)
    col1.metric("总调用次数", summary["calls"])
    col2.metric("总费用", f"${summary['cost_usd']:.6f}")
    col3.metric("使用模型数", summary["models"])
    col4.metric("失败调用", summary["failed_calls"])
    col5.metric("预算状态", budget["status"])

    if summary["unpriced_calls"] > 0:
        models = "、".join(summary["unpriced_models"][:8]) or "未知模型"
        st.warning(
            f"有 {summary['unpriced_calls']} 次调用疑似未计价（cost=0 且 priced=false）：{models}。"
            "请检查 pricing.json 或运行 scripts/sync_litellm_pricing.py。"
        )
    if summary["estimated_calls"] > 0:
        st.info(
            f"有 {summary['estimated_calls']} 次调用上游未返回 usage，"
            "费用与 token 为本地估算（usage_source=estimated），请勿当作真实账单。"
        )

    st.subheader("预算使用情况")
    if budget["is_default"]:
        st.caption("该项目未显式设置预算，以下按内置默认值（日 $5 / 月 $50）展示。")
    cg1, cg2 = st.columns(2)
    with cg1:
        st.caption(f"今日: ${budget['daily_cost']:.4f} / ${budget['daily_limit']:.2f} ({budget['daily_pct']}%)")
        st.progress(min(max(budget["daily_pct"] / 100, 0.0), 1.0))
    with cg2:
        st.caption(f"本月: ${budget['monthly_cost']:.4f} / ${budget['monthly_limit']:.2f} ({budget['monthly_pct']}%)")
        st.progress(min(max(budget["monthly_pct"] / 100, 0.0), 1.0))

    st.subheader("费用趋势")
    if overview["by_day"]:
        df_day = pd.DataFrame(overview["by_day"]).set_index("day")
        c1, c2 = st.columns(2)
        with c1:
            st.line_chart(df_day["cost_usd"], use_container_width=True)
        with c2:
            st.bar_chart(df_day["calls"], use_container_width=True)
    else:
        st.info("所选时间范围内暂无调用记录。")

    st.subheader("模型成本占比")
    if overview["by_model"]:
        df_model = pd.DataFrame(overview["by_model"])[
            ["model", "calls", "input_tokens", "output_tokens", "cached_tokens", "cost_usd"]
        ]
        st.dataframe(df_model, use_container_width=True, hide_index=True)
        if df_model["cost_usd"].sum() > 0:
            st.bar_chart(df_model.set_index("model")["cost_usd"], use_container_width=True)
        else:
            st.info("费用均为 $0（可能未计价或为免费模型）。")
    else:
        st.info("暂无模型统计数据。")

    st.subheader("最近调用记录")
    if recent:
        df_calls = pd.DataFrame(recent)[
            [
                "created_at", "request_id", "model", "status_code", "cost_usd",
                "usage_source", "error_msg", "input_tokens", "output_tokens", "cached_tokens",
                "endpoint", "latency_ms", "ttft_ms", "feature", "session_id",
            ]
        ]
        st.dataframe(
            df_calls,
            use_container_width=True,
            hide_index=True,
            column_config={
                "created_at": st.column_config.TextColumn("时间", width=145),
                "request_id": st.column_config.TextColumn("请求 ID", width=68),
                "model": st.column_config.TextColumn("模型", width=130),
                "status_code": st.column_config.NumberColumn("状态", width=56),
                "cost_usd": st.column_config.NumberColumn("费用", format="$%.4f", width=86),
                "usage_source": st.column_config.TextColumn("来源", width=74),
                "error_msg": st.column_config.TextColumn("错误", width=140),
                "input_tokens": st.column_config.NumberColumn("输入 Tok", width=78),
                "output_tokens": st.column_config.NumberColumn("输出 Tok", width=78),
                "cached_tokens": st.column_config.NumberColumn("缓存 Tok", width=78),
                "endpoint": st.column_config.TextColumn("端点", width=122),
                "latency_ms": st.column_config.NumberColumn("延迟 ms", width=68),
                "ttft_ms": st.column_config.NumberColumn("首字 ms", width=68),
                "feature": st.column_config.TextColumn("功能", width=70),
                "session_id": st.column_config.TextColumn("会话", width=88),
            },
        )
    else:
        st.info("暂无调用记录。")

    st.subheader("导出")
    csv_text = export_calls_csv(conn, project, days)
    st.download_button(
        "下载 CSV",
        data=("\ufeff" + csv_text).encode("utf-8"),
        file_name=f"sentinel_{project}_{days}d.csv",
        mime="text/csv",
        disabled=not csv_text.strip().splitlines()[1:],
    )
finally:
    conn.close()
