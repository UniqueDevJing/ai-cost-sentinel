"""AI Cost Sentinel 代理服务"""

from __future__ import annotations

import asyncio
import hmac
import logging
from contextlib import asynccontextmanager

import config
from alerter.budget import check_and_alert
from alerter.budget import close_client as close_alert_client
from alerter.loop_guard import loop_guard
from config import get_unpriced_stats
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from proxy.forwarder import (
    close_client,
    estimate_request_tokens,
    estimate_reservation_micros,
    forward_request,
    is_allowed_path,
)
from proxy.rate_limit import check_and_acquire
from tracker.db import (
    apply_retention,
    build_daily_rollups,
    export_csv,
    forecast_exhaustion,
    get_active_reserved_micros,
    get_attribution_stats,
    get_budget,
    get_daily_cost_micros,
    get_monthly_cost_micros,
    get_recent_calls,
    get_rollups,
    get_stats,
    init_db,
    release_reservation,
    reserve_budget,
    setup_budget,
)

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


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 价格表为空时拒绝启动：静默以零成本运行会让预算/告警全部失效
    if config.pricing_entry_count() == 0:
        message = (
            f"价格表为空或加载失败（SENTINEL_PRICING_FILE={config.PRICING_FILE!r}），"
            "拒绝以零成本模式启动；请检查价格表路径/JSON 后重试"
        )
        logger.error(message)
        raise RuntimeError(message)
    await init_db()
    if config.RETENTION_DAYS > 0:
        deleted = await apply_retention()
        logger.info(
            "保留期 %d 天：已生成 daily_rollups 并删除超期原始 calls %d 行",
            config.RETENTION_DAYS, deleted,
        )
    if not config.ADMIN_TOKEN:
        logger.warning(
            "未配置 SENTINEL_ADMIN_TOKEN：/sentinel/stats、/calls、/budget、/export/csv 等管理接口将一律返回 403"
        )
    if not config.PROJECTS_MAP:
        if config.anonymous_mode():
            logger.warning(
                "未配置凭证→项目映射且匿名模式开启（SENTINEL_ALLOW_ANONYMOUS 或 BYOK）："
                "所有请求归入 default 项目，客户端自报的 x-sentinel-project 会被忽略"
            )
        else:
            logger.warning(
                "未配置凭证→项目映射且已配上游 Key：数据面 fail-closed，"
                "无有效凭证的 /v1/* 请求将返回 401（防开放代理）；"
                "请配置 SENTINEL_PROJECTS，或仅在可信内网显式设置 SENTINEL_ALLOW_ANONYMOUS=1"
            )
    if config.BUDGET_MODE != "reject":
        logger.warning("SENTINEL_BUDGET_MODE=%s：超预算只告警不拦截", config.BUDGET_MODE)
    logger.info("AI Cost Sentinel 启动")
    yield
    await close_client()
    await close_alert_client()
    logger.info("AI Cost Sentinel 关闭")


app = FastAPI(title="AI Cost Sentinel", version="0.6.0", lifespan=lifespan)


async def _stream_with_alert(generator, project: str, lease=None):
    try:
        async for chunk in generator:
            yield chunk
    finally:
        if lease is not None:
            lease.release()
        _fire_alert(project)


def _rate_headers(remaining: dict) -> dict:
    headers = {}
    for key, val in (remaining or {}).items():
        if val is not None:
            headers[f"x-ratelimit-remaining-{key}"] = str(val)
    return headers


def _validate_project(project: str) -> str:
    if not config.PROJECT_NAME_RE.match(project or ""):
        raise HTTPException(status_code=422, detail=f"项目名非法: {project!r}（1-64 位字母/数字/_/-）")
    return project


@app.api_route("/v1/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
async def proxy_v1(request: Request, path: str):
    if not is_allowed_path(path):
        return JSONResponse(status_code=404, content={"error": f"路径 /{path} 不被支持"})
    body = await request.body()

    # 项目身份只从凭证解析，忽略客户端自报的 x-sentinel-project
    project = config.resolve_project(request.headers)
    if project is None:
        return JSONResponse(status_code=401, content={"error": "凭证无效或未映射到任何项目"})
    if request.headers.get("x-sentinel-project"):
        logger.debug("忽略客户端自报的 x-sentinel-project 请求头")

    session_id = request.headers.get("x-sentinel-session", "").strip()[:64]
    loop_hit, hit_count = loop_guard.check_and_record(
        project=project,
        session_id=session_id,
        body=body,
        limit=config.LOOP_GUARD_LIMIT,
        window_seconds=config.LOOP_GUARD_WINDOW,
    )
    if loop_hit:
        return JSONResponse(
            status_code=429,
            content={
                "error": "检测到疑似 Agent 死循环重复请求，已触发熔断止损",
                "reason": "loop_detected",
                "hits": hit_count,
                "project": project,
            },
        )

    est_input, est_output = estimate_request_tokens(body)
    rate = check_and_acquire(project, est_input + est_output)
    if not rate["ok"]:
        return JSONResponse(
            status_code=429,
            content={
                "error": "请求过于频繁，已触发项目级限流",
                "reason": "rate_limited",
                "limit": rate["reason"],
                "retry_after": rate["retry_after"],
                "project": project,
            },
            headers={"retry-after": str(rate["retry_after"]), **_rate_headers(rate["remaining"])},
        )
    lease = rate["lease"]

    reservation_id = ""
    if config.BUDGET_MODE == "reject":
        # 预留占额：并发请求在同一事务内串行判断，不再同时通过再一起超支。
        # notify_only 模式不预留，行为与旧版一致（只告警）。
        reservation = await reserve_budget(project, estimate_reservation_micros(body))
        if not reservation["ok"]:
            lease.release()
            scope = reservation["scope"]
            return JSONResponse(
                status_code=422,
                content={
                    "error": f"预算超限：{'日' if scope == 'daily' else '月'}预算已耗尽，请求被拒绝",
                    "reason": "budget_exceeded",
                    "scope": scope,
                    "spent": round(reservation["spent_micros"] / MICROS, 6),
                    "reserved": round(reservation["reserved_micros"] / MICROS, 6),
                    "limit": round(reservation["limit_micros"] / MICROS, 6),
                    "project": project,
                },
                headers=_rate_headers(rate["remaining"]),
            )
        reservation_id = reservation["reservation_id"]

    try:
        result = await forward_request(
            method=request.method,
            path=f"/{path}",
            headers=dict(request.headers),
            body=body,
            query_params=str(request.query_params) if request.query_params else "",
            project=project,
            reservation_id=reservation_id,
        )
    except Exception:
        # 细节只进日志，不回给客户端
        logger.exception("代理失败")
        lease.release()
        await release_reservation(reservation_id)
        return JSONResponse(status_code=502, content={"error": "上游请求失败"})

    if result.get("stream") is not None:
        # 真正的流式：边收边发；成本在流结束后才可算出，故不带 x-sentinel-cost
        headers = dict(result.get("headers") or {})
        headers.setdefault("content-type", "text/event-stream")
        headers["cache-control"] = "no-cache"
        headers["x-sentinel-request-id"] = result["request_id"]
        headers.update(_rate_headers(rate["remaining"]))
        return StreamingResponse(
            _stream_with_alert(result["stream"], project, lease),
            status_code=result["status_code"],
            headers=headers,
        )

    lease.release()
    # 异步触发预算告警（不阻塞响应）
    _fire_alert(project)

    headers = dict(result.get("headers") or {})
    headers.setdefault("content-type", "application/json")
    headers["x-sentinel-cost"] = f"{result.get('cost_micros', 0) / MICROS:.6f}"
    headers["x-sentinel-request-id"] = result["request_id"]
    if result.get("usage_source"):
        headers["x-sentinel-usage-source"] = result["usage_source"]
    headers.update(_rate_headers(rate["remaining"]))
    return Response(
        content=result["body"],
        status_code=result["status_code"],
        headers=headers,
    )


@app.get("/sentinel/health")
async def health():
    pricing_rules = config.pricing_entry_count()
    return {
        "status": "ok" if pricing_rules > 0 else "degraded",
        "version": "0.6.0",
        "budget_mode": config.BUDGET_MODE,
        "admin_auth": bool(config.ADMIN_TOKEN),
        "project_mapping": bool(config.PROJECTS_MAP),
        "anonymous_mode": config.anonymous_mode(),
        "inject_stream_usage": config.INJECT_STREAM_USAGE,
        "unpriced_requests": get_unpriced_stats(),
        "timezone": config.TIMEZONE,
        "pricing_version": config.pricing_version(),
        "pricing_rules": pricing_rules,
        "alert_thresholds": list(config.ALERT_THRESHOLDS),
        "retention_days": config.RETENTION_DAYS,
        "rate_limit": {
            "rpm": config.RATE_LIMIT_RPM,
            "tpm": config.RATE_LIMIT_TPM,
            "concurrency": config.RATE_LIMIT_CONCURRENCY,
            "scope": "single-process",
        },
    }


@app.get("/sentinel/stats")
async def stats(project: str = "default", days: int = Query(30, ge=1, le=365), _: bool = Depends(verify_admin)):
    _validate_project(project)
    data = await get_stats(project, days)
    budget = await get_budget(project)
    return {**data, "budget": budget, "unpriced_requests": get_unpriced_stats()}


@app.get("/sentinel/calls")
async def calls(limit: int = Query(50, ge=1, le=1000), project: str = None, _: bool = Depends(verify_admin)):
    if project:
        _validate_project(project)
    data = await get_recent_calls(limit, project)
    return {"calls": data}


@app.post("/sentinel/budget")
async def set_budget(project: str = "default", daily: float = 5.0, monthly: float = 50.0, _: bool = Depends(verify_admin)):
    _validate_project(project)
    try:
        await setup_budget(project, daily, monthly)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"status": "ok", "project": project, "daily": daily, "monthly": monthly}


@app.get("/sentinel/budget")
async def budget_status(project: str = "default", _: bool = Depends(verify_admin)):
    _validate_project(project)
    budget = await get_budget(project)
    daily = await get_daily_cost_micros(project)
    monthly = await get_monthly_cost_micros(project)
    return {
        **budget,
        "daily_cost_micros": daily,
        "monthly_cost_micros": monthly,
        "daily_cost": daily / MICROS,
        "monthly_cost": monthly / MICROS,
        "reserved_micros": await get_active_reserved_micros(project),
        "timezone": config.TIMEZONE,
        "forecast": await forecast_exhaustion(project),
        "alert_thresholds": list(config.ALERT_THRESHOLDS),
        "daily_pct": round(daily / budget["daily_limit_micros"] * 100, 1) if budget["daily_limit_micros"] > 0 else 0,
        "monthly_pct": round(monthly / budget["monthly_limit_micros"] * 100, 1) if budget["monthly_limit_micros"] > 0 else 0,
    }


@app.get("/sentinel/export/csv")
async def export(project: str = "default", days: int = Query(30, ge=1, le=365), _: bool = Depends(verify_admin)):
    _validate_project(project)
    csv_data = await export_csv(project, days)
    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"content-disposition": f"attachment; filename=sentinel_{project}_{days}d.csv"},
    )


@app.get("/sentinel/rollups")
async def rollups(project: str = "default", days: int = Query(30, ge=1, le=365), _: bool = Depends(verify_admin)):
    _validate_project(project)
    return {"rollups": await get_rollups(project, days),
            "retention_days": config.RETENTION_DAYS}


@app.post("/sentinel/rollups/rebuild")
async def rollups_rebuild(_: bool = Depends(verify_admin)):
    groups = await build_daily_rollups()
    deleted = await apply_retention()
    return {"status": "ok", "rollup_groups": groups, "retention_deleted": deleted}


@app.get("/sentinel/attribution")
async def attribution(project: str = "default", days: int = Query(30, ge=1, le=365),
                      dimension: str = "user", _: bool = Depends(verify_admin)):
    _validate_project(project)
    try:
        data = await get_attribution_stats(project, days, dimension)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"dimension": dimension, "rows": data}


@app.get("/sentinel/compare")
async def compare(project: str = "default", days: int = Query(30, ge=1, le=365), _: bool = Depends(verify_admin)):
    _validate_project(project)
    data = await get_stats(project, days)
    return {"models": data["by_model"]}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
