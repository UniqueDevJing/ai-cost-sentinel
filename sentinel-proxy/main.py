"""AI Cost Sentinel 代理服务"""

from __future__ import annotations
import asyncio
import hmac
import logging
import math
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Depends, HTTPException, Query
from fastapi.responses import Response, StreamingResponse, JSONResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

import config
from config import get_unpriced_stats
from tracker.db import (
    init_db, get_stats, get_recent_calls, get_budget, setup_budget,
    export_csv, get_daily_cost_micros, get_monthly_cost_micros, log_call,
)
from proxy.forwarder import forward_request, ALLOWED_PREFIXES, close_client, is_allowed_path
from alerter.budget import check_and_alert, close_client as close_alert_client

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger(__name__)

security = HTTPBearer(auto_error=False)

MICROS = config.MICROS

# 保住后台任务引用，避免被 GC 提前回收
_background_tasks: set[asyncio.Task] = set()


def _fire_alert(project: str) -> None:
    try:
        task = asyncio.create_task(check_and_alert(project))
    except RuntimeError:  # 事件循环正在关闭
        return
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def verify_admin(creds: HTTPAuthorizationCredentials = Depends(security)):
    token = config.ADMIN_TOKEN
    if not token:
        # 未配置管理令牌时一律拒绝，不静默放行
        raise HTTPException(status_code=403, detail="未配置 SENTINEL_ADMIN_TOKEN，管理接口已禁用")
    if creds is None or not hmac.compare_digest(creds.credentials, token):
        raise HTTPException(status_code=403, detail="访问被拒绝")
    return True


async def _log_rejection(status_code: int, project: str, endpoint: str, error_msg: str) -> None:
    """404/401/422 也写入 calls，保证拒绝与故障可审计。"""
    try:
        await log_call(
            model="unknown", endpoint=endpoint, input_tokens=0, output_tokens=0,
            cost_micros=0, usage_source="", latency_ms=0, status_code=status_code,
            project=project, request_id="", error_msg=error_msg[:500],
        )
    except Exception:
        logger.exception("记录拒绝请求出错")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    if config.pricing_entry_count() == 0:
        logger.error(
            "价格表为空（%s）：拒绝以零计费模式启动，请检查 pricing.json 或 SENTINEL_PRICING_FILE",
            config.PRICING_FILE,
        )
        raise RuntimeError("价格表为空，无法启动 AI Cost Sentinel")
    logger.info("价格表已加载：%d 条规则（%s）", config.pricing_entry_count(), config.PRICING_FILE)
    if not config.ADMIN_TOKEN:
        logger.warning(
            "未配置 SENTINEL_ADMIN_TOKEN：/sentinel/stats、/calls、/budget、/export/csv 等管理接口将一律返回 403"
        )
    if not config.PROJECTS_MAP:
        logger.warning(
            "未配置凭证→项目映射（SENTINEL_PROJECTS / SENTINEL_PROJECTS_FILE）：所有请求归入 default 项目，客户端自报的 x-sentinel-project 会被忽略"
        )
    if config.BUDGET_MODE != "reject":
        logger.warning("SENTINEL_BUDGET_MODE=%s：超预算只告警不拦截", config.BUDGET_MODE)
    logger.info("AI Cost Sentinel 启动")
    yield
    await close_client()
    await close_alert_client()
    logger.info("AI Cost Sentinel 关闭")


app = FastAPI(title="AI Cost Sentinel", version="0.3.0", lifespan=lifespan)


async def _stream_with_alert(generator, project: str):
    try:
        async for chunk in generator:
            yield chunk
    finally:
        _fire_alert(project)


@app.api_route("/v1/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
async def proxy_v1(request: Request, path: str):
    if not is_allowed_path(path):
        await _log_rejection(404, "unknown", f"/{path}", "路径不被支持")
        return JSONResponse(status_code=404, content={"error": f"路径 /{path} 不被支持"})
    body = await request.body()

    # 项目身份只从凭证解析，忽略客户端自报的 x-sentinel-project
    project = config.resolve_project(request.headers)
    if project is None:
        await _log_rejection(401, "unknown", f"/{path}", "凭证无效或未映射到任何项目")
        return JSONResponse(status_code=401, content={"error": "凭证无效或未映射到任何项目"})
    if request.headers.get("x-sentinel-project"):
        logger.debug("忽略客户端自报的 x-sentinel-project 请求头")

    if config.BUDGET_MODE == "reject":
        budget = await get_budget(project)
        daily = await get_daily_cost_micros(project)
        monthly = await get_monthly_cost_micros(project)
        if budget["daily_limit_micros"] > 0 and daily >= budget["daily_limit_micros"]:
            await _log_rejection(422, project, f"/{path}", "预算超限：日预算已耗尽")
            return JSONResponse(
                status_code=422,
                content={
                    "error": "预算超限：日预算已耗尽，请求被拒绝",
                    "reason": "budget_exceeded",
                    "scope": "daily",
                    "daily_cost": round(daily / MICROS, 6),
                    "daily_limit": budget["daily_limit"],
                    "project": project,
                },
            )
        if budget["monthly_limit_micros"] > 0 and monthly >= budget["monthly_limit_micros"]:
            await _log_rejection(422, project, f"/{path}", "预算超限：月预算已耗尽")
            return JSONResponse(
                status_code=422,
                content={
                    "error": "预算超限：月预算已耗尽，请求被拒绝",
                    "reason": "budget_exceeded",
                    "scope": "monthly",
                    "monthly_cost": round(monthly / MICROS, 6),
                    "monthly_limit": budget["monthly_limit"],
                    "project": project,
                },
            )

    try:
        result = await forward_request(
            method=request.method,
            path=f"/{path}",
            headers=dict(request.headers),
            body=body,
            query_params=str(request.query_params) if request.query_params else "",
            project=project,
        )
    except Exception as e:
        # 细节只进日志，不回给客户端
        logger.exception("代理失败")
        return JSONResponse(status_code=502, content={"error": "上游请求失败"})

    if result.get("stream") is not None:
        # 真正的流式：边收边发；成本在流结束后才可算出，故不带 x-sentinel-cost
        headers = dict(result.get("headers") or {})
        headers.setdefault("content-type", "text/event-stream")
        headers["cache-control"] = "no-cache"
        headers["x-sentinel-request-id"] = result["request_id"]
        return StreamingResponse(
            _stream_with_alert(result["stream"], project),
            status_code=result["status_code"],
            headers=headers,
        )

    # 异步触发预算告警（不阻塞响应）
    _fire_alert(project)

    headers = dict(result.get("headers") or {})
    headers.setdefault("content-type", "application/json")
    headers["x-sentinel-cost"] = f"{result.get('cost_micros', 0) / MICROS:.6f}"
    headers["x-sentinel-request-id"] = result["request_id"]
    if result.get("usage_source"):
        headers["x-sentinel-usage-source"] = result["usage_source"]
    return Response(
        content=result["body"],
        status_code=result["status_code"],
        headers=headers,
    )


@app.get("/sentinel/health")
async def health():
    return {
        "status": "ok",
        "version": "0.3.0",
        "budget_mode": config.BUDGET_MODE,
        "admin_auth": bool(config.ADMIN_TOKEN),
        "project_mapping": bool(config.PROJECTS_MAP),
        "pricing_rules": config.pricing_entry_count(),
        "unpriced_requests": get_unpriced_stats(),
    }


@app.get("/sentinel/stats")
async def stats(
    project: str = Query("default", pattern=config.PROJECT_NAME_RE.pattern),
    days: int = Query(30, ge=1, le=3650),
    _: bool = Depends(verify_admin),
):
    data = await get_stats(project, days)
    budget = await get_budget(project)
    return {**data, "budget": budget, "unpriced_requests": get_unpriced_stats()}


@app.get("/sentinel/calls")
async def calls(
    limit: int = Query(50, ge=1, le=1000),
    project: str | None = Query(None, pattern=config.PROJECT_NAME_RE.pattern),
    _: bool = Depends(verify_admin),
):
    data = await get_recent_calls(limit, project)
    return {"calls": data}


@app.post("/sentinel/budget")
async def set_budget(
    project: str = Query("default", pattern=config.PROJECT_NAME_RE.pattern),
    daily: float = 5.0,
    monthly: float = 50.0,
    _: bool = Depends(verify_admin),
):
    if not (math.isfinite(daily) and math.isfinite(monthly)) or daily <= 0 or monthly <= 0:
        raise HTTPException(status_code=422, detail="预算必须为有限正数")
    await setup_budget(project, daily, monthly)
    return {"status": "ok", "project": project, "daily": daily, "monthly": monthly}


@app.get("/sentinel/budget")
async def budget_status(
    project: str = Query("default", pattern=config.PROJECT_NAME_RE.pattern),
    _: bool = Depends(verify_admin),
):
    budget = await get_budget(project)
    daily = await get_daily_cost_micros(project)
    monthly = await get_monthly_cost_micros(project)
    return {
        **budget,
        "daily_cost_micros": daily,
        "monthly_cost_micros": monthly,
        "daily_cost": daily / MICROS,
        "monthly_cost": monthly / MICROS,
        "daily_pct": round(daily / budget["daily_limit_micros"] * 100, 1) if budget["daily_limit_micros"] > 0 else 0,
        "monthly_pct": round(monthly / budget["monthly_limit_micros"] * 100, 1) if budget["monthly_limit_micros"] > 0 else 0,
    }


@app.get("/sentinel/export/csv")
async def export(
    project: str = Query("default", pattern=config.PROJECT_NAME_RE.pattern),
    days: int = Query(30, ge=1, le=3650),
    _: bool = Depends(verify_admin),
):
    csv_data = await export_csv(project, days)
    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"content-disposition": f"attachment; filename=sentinel_{project}_{days}d.csv"},
    )


@app.get("/sentinel/compare")
async def compare(
    project: str = Query("default", pattern=config.PROJECT_NAME_RE.pattern),
    days: int = Query(30, ge=1, le=3650),
    _: bool = Depends(verify_admin),
):
    data = await get_stats(project, days)
    return {"models": data["by_model"]}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
