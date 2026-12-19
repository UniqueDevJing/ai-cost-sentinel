"""透明代理转发器"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
import uuid

import config
import httpx
from config import calculate_cost_breakdown, calculate_cost_micros
from tracker.db import commit_reservation, log_call, release_reservation

logger = logging.getLogger(__name__)

# 白名单根路径（段级精确匹配）：根路径本身或其子路径（段边界）才放行。
# 旧实现用字符串前缀匹配，chatXYZ / embeddingsXYZ 等伪造路径也会被放行。
ALLOWED_PATHS = (
    "chat/completions",
    "completions",
    "embeddings",
    "models",
    "images",
    "moderations",
)
# 向后兼容别名（旧名语义已收紧为段级匹配，勿再做 startswith 判断）
ALLOWED_PREFIXES = ALLOWED_PATHS

# 编码后的分隔符/点段：%2f / %5c / %2e 及其组合一律拒绝，防二次解码绕过
_ENCODED_SEPARATOR_RE = re.compile(r"%(?:2f|5c|2e)", re.IGNORECASE)


def is_allowed_path(path: str) -> bool:
    """段级白名单校验：path 为 /v1 之后的相对路径（可带或不带前导 /）。

    放行：chat/completions、completions、embeddings、models、images、
    moderations 及其子路径（如 models/gpt-4o、images/generations）。
    拒绝：chatXYZ 等同前缀伪造、含 .. / . 段、空段（//）、反斜杠、
    编码分隔符（%2f/%5c/%2e）。
    """
    if not path or "\\" in path or _ENCODED_SEPARATOR_RE.search(path):
        return False
    normalized = path.removeprefix("/").removesuffix("/")
    if not normalized:
        return False
    segments = normalized.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        return False
    return any(
        normalized == root or normalized.startswith(root + "/")
        for root in ALLOWED_PATHS
    )

# 请求头：逐跳头 + 由代理自己重建的头 + 所有 x-sentinel-*（绝不转发给上游）
_STRIP_REQUEST_HEADERS = {
    "host", "authorization", "content-length", "connection", "keep-alive",
    "transfer-encoding", "upgrade", "te", "trailer",
    "proxy-authorization", "proxy-authenticate", "accept-encoding",
}
# 响应头：逐跳头 + 与解码后的 body 不再匹配的头（httpx 已自动解压）
_STRIP_RESPONSE_HEADERS = {
    "content-length", "content-encoding", "connection", "keep-alive",
    "transfer-encoding", "upgrade", "te", "trailer",
    "proxy-authorization", "proxy-authenticate",
}

# 单个 SSE 帧缓冲上限，防止异常上游把内存撑爆
_MAX_FRAME_BYTES = 4 * 1024 * 1024

_client: httpx.AsyncClient | None = None
_client_loop = None


def _get_client() -> httpx.AsyncClient:
    """复用同一个 httpx 客户端（连接池）；跨事件循环时重建。"""
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is None or _client.is_closed or _client_loop is not loop:
        _client = httpx.AsyncClient(timeout=config.UPSTREAM_TIMEOUT)
        _client_loop = loop
    return _client


async def close_client() -> None:
    global _client, _client_loop
    if _client is not None and not _client.is_closed:
        try:
            await _client.aclose()
        except Exception:  # pragma: no cover - 关闭失败不影响主流程
            logger.warning("关闭上游客户端失败", exc_info=True)
    _client = None
    _client_loop = None


# ============================================================
# 归因（P2）：header 维度，受限 property，不存 prompt 原文
# ============================================================
# x-sentinel-user / x-sentinel-tags（逗号分隔，<=8 个、每个 <=64 字符）/
# x-sentinel-trace-id（<=128）/ x-sentinel-properties（JSON 对象，<=8 键，
# 键 [A-Za-z0-9_-]{1,32}，值仅标量且字符串 <=64）。超限/非法一律丢弃
# 该维度并打 WARNING，绝不因归因头拒绝业务请求，也绝不转发给上游
# （x-sentinel-* 已在 _prepare_request_headers 剥离）。
_PROPERTY_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


def parse_attribution(lower_headers: dict) -> dict:
    user_id = (lower_headers.get("x-sentinel-user") or "").strip()[:128]
    trace_id = (lower_headers.get("x-sentinel-trace-id") or "").strip()[:128]
    tags = []
    for raw in (lower_headers.get("x-sentinel-tags") or "").split(","):
        tag = raw.strip()[:64]
        if tag and tag not in tags:
            tags.append(tag)
        if len(tags) >= 8:
            break
    properties: dict = {}
    raw_props = lower_headers.get("x-sentinel-properties") or ""
    if raw_props:
        try:
            parsed = json.loads(raw_props)
        except ValueError:
            parsed = None
            logger.warning("x-sentinel-properties 不是合法 JSON，已丢弃归因 property")
        if isinstance(parsed, dict):
            for key, val in list(parsed.items())[:8]:
                if not _PROPERTY_KEY_RE.match(str(key)):
                    continue
                if isinstance(val, bool) or val is None or isinstance(val, (int, float)):
                    properties[str(key)] = val
                elif isinstance(val, str):
                    properties[str(key)] = val[:64]
                # dict/list 等嵌套值丢弃：property 只收标量，防滥用为数据通道
        elif parsed is not None:
            logger.warning("x-sentinel-properties 不是 JSON 对象，已丢弃")
    return {"user_id": user_id, "tags": tags, "trace_id": trace_id,
            "properties": properties}


# ============================================================
# 入口
# ============================================================

async def forward_request(
    method: str,
    path: str,
    headers: dict,
    body: bytes,
    query_params: str = "",
    project: str = "default",
    reservation_id: str = "",
) -> dict:
    # 全长 uuid：8 位前缀碰撞面过大，且 request_id 是记账幂等键
    request_id = str(uuid.uuid4())
    start = time.time()

    url = f"{config.UPSTREAM_BASE_URL}{path}"
    if query_params:
        url += f"?{query_params}"

    fwd_headers = _prepare_request_headers(headers)
    lower_headers = {k.lower(): str(v).strip() for k, v in dict(headers).items()}
    feature = lower_headers.get("x-sentinel-feature", "")[:64]
    session_id = lower_headers.get("x-sentinel-session", "")[:64]
    attribution = parse_attribution(lower_headers)
    model = _get_model(body)
    is_stream = _is_stream(body)

    client = _get_client()

    if is_stream:
        upstream_body, want_usage = _prepare_stream_body(body)
        try:
            req = client.build_request(method, url, headers=fwd_headers, content=upstream_body)
            resp = await client.send(req, stream=True)
        except Exception as e:
            logger.error("转发失败: %s", e)
            await _log_upstream_failure(
                request_id=request_id, path=path, project=project, model=model,
                start=start, error=str(e), feature=feature, session_id=session_id,
                attribution=attribution, reservation_id=reservation_id,
            )
            return _error_result(str(e), model, request_id)

        return {
            "status_code": resp.status_code,
            "headers": _filter_response_headers(resp.headers),
            "is_stream": True,
            # 真正的流式：边收边发，调用记录在流结束后落库
            "stream": _stream_and_track(
                resp, request_id=request_id, path=path, project=project,
                model_hint=model, want_usage=want_usage,
                prompt_text=_extract_prompt_text(body), start=start,
                feature=feature, session_id=session_id, reservation_id=reservation_id,
                attribution=attribution,
            ),
            "model": model,
            "request_id": request_id,
        }

    try:
        resp = await client.request(method, url, headers=fwd_headers, content=body)
    except Exception as e:
        logger.error("转发失败: %s", e)
        await _log_upstream_failure(
            request_id=request_id, path=path, project=project, model=model,
            start=start, error=str(e), feature=feature, session_id=session_id,
            attribution=attribution, reservation_id=reservation_id,
        )
        return _error_result(str(e), model, request_id)

    result = _parse_normal_response(resp)
    latency = int((time.time() - start) * 1000)
    final_model = result.get("model") or model or "unknown"
    cached_t = result.get("cached_tokens", 0)
    creation_t = result.get("cache_creation_tokens", 0)
    breakdown = calculate_cost_breakdown(
        final_model, result.get("input_tokens", 0), result.get("output_tokens", 0),
        cached_t, creation_t,
    )
    cost_micros = breakdown["total_micros"]
    await log_call(
        model=final_model,
        endpoint=path,
        input_tokens=result.get("input_tokens", 0),
        output_tokens=result.get("output_tokens", 0),
        cached_tokens=cached_t,
        cache_creation_tokens=creation_t,
        cost_micros=cost_micros,
        usage_source=result.get("usage_source", ""),
        latency_ms=latency,
        ttft_ms=latency if result["status_code"] == 200 else 0,
        feature=feature,
        session_id=session_id,
        cost_breakdown=breakdown,
        pricing_version=breakdown["pricing_version"],
        **attribution,
        status_code=result["status_code"],
        project=project,
        request_id=request_id,
        error_msg=result.get("error", ""),
    )
    if reservation_id:
        if result["status_code"] < 400:
            await commit_reservation(reservation_id, cost_micros)
        else:
            await release_reservation(reservation_id)
    result["cost_micros"] = cost_micros
    result["cost_usd"] = cost_micros / config.MICROS
    result["request_id"] = request_id
    result["latency_ms"] = latency
    return result


async def _log_upstream_failure(
    *,
    request_id: str,
    path: str,
    project: str,
    model: str,
    start: float,
    error: str,
    feature: str = "",
    session_id: str = "",
    attribution: dict | None = None,
    reservation_id: str = "",
) -> None:
    """上游连接失败也要落一条 502 记录并释放预留，便于排查与对账。"""
    latency = int((time.time() - start) * 1000)
    try:
        await log_call(
            model=model or "unknown",
            endpoint=path,
            input_tokens=0,
            output_tokens=0,
            cost_micros=0,
            usage_source="",
            latency_ms=latency,
            ttft_ms=0,
            feature=feature,
            session_id=session_id,
            **(attribution or {}),
            status_code=502,
            project=project,
            request_id=request_id,
            error_msg=error,
        )
    except Exception:
        logger.exception("记录上游失败调用失败")
    if reservation_id:
        try:
            await release_reservation(reservation_id)
        except Exception:
            logger.exception("释放预算预留失败")


def _error_result(error: str, model: str, request_id: str) -> dict:
    """502 只回笼统错误，细节只进日志（避免泄露上游 URL 等内部信息）。"""
    return {
        "status_code": 502,
        "headers": {"content-type": "application/json"},
        "body": json.dumps({"error": "上游请求失败"}).encode(),
        "is_stream": False,
        "model": model,
        "input_tokens": 0,
        "output_tokens": 0,
        "usage_source": "",
        "cost_micros": 0,
        "cost_usd": 0.0,
        "request_id": request_id,
        "error": error,
    }


# ============================================================
# 非流式
# ============================================================

def _extract_cached_tokens(usage: dict) -> int:
    """兼容 OpenAI (prompt_tokens_details.cached_tokens) 与 DeepSeek (prompt_cache_hit_tokens)。"""
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict) and details.get("cached_tokens") is not None:
        return int(details.get("cached_tokens") or 0)
    if usage.get("prompt_cache_hit_tokens") is not None:
        return int(usage.get("prompt_cache_hit_tokens") or 0)
    return 0


def _extract_cache_creation_tokens(usage: dict) -> int:
    """兼容 Anthropic cache_creation_input_tokens 与 OpenAI details 写法。"""
    if usage.get("cache_creation_input_tokens") is not None:
        return int(usage.get("cache_creation_input_tokens") or 0)
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict) and details.get("cache_creation_tokens") is not None:
        return int(details.get("cache_creation_tokens") or 0)
    return 0


def _parse_normal_response(resp: httpx.Response) -> dict:
    resp_body = resp.content
    input_t = output_t = cached_t = creation_t = 0
    model = ""
    usage_source = ""
    if resp.status_code == 200 and resp_body:
        try:
            data = json.loads(resp_body)
            if isinstance(data, dict):
                model = data.get("model", "") or ""
                usage = data.get("usage") or {}
                if isinstance(usage, dict) and usage:
                    input_t = usage.get("prompt_tokens", 0) or 0
                    output_t = usage.get("completion_tokens", 0) or 0
                    cached_t = _extract_cached_tokens(usage)
                    creation_t = _extract_cache_creation_tokens(usage)
                    usage_source = "upstream"
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass
    return {
        "status_code": resp.status_code,
        "headers": _filter_response_headers(resp.headers),
        "body": resp_body,
        "is_stream": False,
        "model": model,
        "input_tokens": input_t,
        "output_tokens": output_t,
        "cached_tokens": cached_t,
        "cache_creation_tokens": creation_t,
        "usage_source": usage_source,
        "error": "" if resp.status_code < 400 else f"HTTP {resp.status_code}",
    }


# ============================================================
# 流式
# ============================================================

class _StreamState:
    def __init__(self) -> None:
        self.model = ""
        self.input_tokens = 0
        self.output_tokens = 0
        self.cached_tokens = 0
        self.cache_creation_tokens = 0
        self.ttft_ms = 0
        self.usage_seen = False
        self.completion_parts: list[str] = []


async def _stream_and_track(
    resp: httpx.Response,
    *,
    request_id: str,
    path: str,
    project: str,
    model_hint: str,
    want_usage: bool,
    prompt_text: str,
    start: float,
    feature: str = "",
    session_id: str = "",
    reservation_id: str = "",
    attribution: dict | None = None,
):
    """边收边发的 async generator；流结束后记录用量与成本。"""
    state = _StreamState()
    buffer = b""
    error = ""
    status_code = resp.status_code
    try:
        async for chunk in resp.aiter_bytes():
            if state.ttft_ms == 0 and chunk.strip():
                state.ttft_ms = max(1, int((time.time() - start) * 1000))
            buffer += chunk
            while True:
                split = _split_sse_frame(buffer)
                if split is None:
                    break
                raw_frame, buffer = split
                out = _handle_frame(raw_frame, state, want_usage)
                if out:
                    yield out
            if len(buffer) > _MAX_FRAME_BYTES:
                logger.warning("SSE 帧超过 %d 字节，放弃解析并原样透传", _MAX_FRAME_BYTES)
                yield buffer
                buffer = b""
        if buffer:
            # 残帧（上游未以 \n\n 结尾）：只做解析，原样透传
            _handle_frame(buffer, state, want_usage)
            yield buffer
    except Exception as exc:  # 上游中途断开
        error = str(exc)
        logger.error("流式转发中断: %s", exc)
    finally:
        try:
            await resp.aclose()
        except Exception:
            logger.warning("关闭上游流失败", exc_info=True)
        await _finalize_stream(
            state, request_id=request_id, path=path, project=project,
            model_hint=model_hint, prompt_text=prompt_text, start=start,
            status_code=status_code, error=error,
            feature=feature, session_id=session_id, reservation_id=reservation_id,
            attribution=attribution,
        )


async def _finalize_stream(
    state: _StreamState,
    *,
    request_id: str,
    path: str,
    project: str,
    model_hint: str,
    prompt_text: str,
    start: float,
    status_code: int,
    error: str,
    feature: str = "",
    session_id: str = "",
    reservation_id: str = "",
    attribution: dict | None = None,
) -> None:
    input_t, output_t = state.input_tokens, state.output_tokens
    usage_source = "upstream"
    if not state.usage_seen:
        if status_code < 400:
            # 上游始终没给 usage：本地估算，并明确标记为 estimated
            input_t = estimate_tokens(prompt_text)
            output_t = estimate_tokens("".join(state.completion_parts))
            usage_source = "estimated"
        else:
            input_t = output_t = 0
            usage_source = ""
    model = state.model or model_hint or "unknown"
    latency = int((time.time() - start) * 1000)
    breakdown = calculate_cost_breakdown(
        model, input_t, output_t, state.cached_tokens, state.cache_creation_tokens
    )
    cost_micros = breakdown["total_micros"]
    try:
        await log_call(
            model=model,
            endpoint=path,
            input_tokens=input_t,
            output_tokens=output_t,
            cached_tokens=state.cached_tokens,
            cache_creation_tokens=state.cache_creation_tokens,
            cost_micros=cost_micros,
            usage_source=usage_source,
            latency_ms=latency,
            ttft_ms=state.ttft_ms,
            feature=feature,
            session_id=session_id,
            cost_breakdown=breakdown,
            pricing_version=breakdown["pricing_version"],
            **(attribution or {}),
            status_code=status_code,
            project=project,
            request_id=request_id,
            error_msg=error or ("" if status_code < 400 else f"HTTP {status_code}"),
        )
        if reservation_id:
            if status_code < 400 and not error:
                await commit_reservation(reservation_id, cost_micros)
            else:
                await release_reservation(reservation_id)
    except Exception:
        # 落账失败时保留预留至 TTL 过期，避免预算被静默低估
        logger.exception("记录流式调用失败")


def _split_sse_frame(buffer: bytes) -> tuple[bytes, bytes] | None:
    """切出最早结束的一帧 SSE（保留原始分隔符，兼容 LF 与 CRLF）。"""
    crlf = buffer.find(b"\r\n\r\n")
    lf = buffer.find(b"\n\n")
    if crlf == -1 and lf == -1:
        return None
    if crlf != -1 and (lf == -1 or crlf < lf):
        end = crlf + 4
    else:
        end = lf + 2
    return buffer[:end], buffer[end:]


def _handle_frame(raw: bytes, state: _StreamState, want_usage: bool) -> bytes | None:
    """解析一帧并累积用量；返回需要转发给客户端的字节（None 表示剥离）。"""
    parsed = _parse_sse_frame(raw)
    if parsed is None:
        return raw
    data, _is_done = parsed
    if not isinstance(data, dict):
        return raw

    usage = data.get("usage")
    if isinstance(usage, dict) and usage:
        state.input_tokens = usage.get("prompt_tokens", state.input_tokens) or 0
        state.output_tokens = usage.get("completion_tokens", state.output_tokens) or 0
        cached = _extract_cached_tokens(usage)
        if cached:
            state.cached_tokens = cached
        creation = _extract_cache_creation_tokens(usage)
        if creation:
            state.cache_creation_tokens = creation
        state.usage_seen = True

    model = data.get("model")
    if model and not state.model:
        state.model = model

    for choice in data.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta") or {}
        message = choice.get("message") or {}
        for container in (delta, message):
            content = container.get("content") if isinstance(container, dict) else None
            if isinstance(content, str):
                state.completion_parts.append(content)

    if not want_usage and _is_usage_only(data):
        return None
    return raw


def _is_usage_only(data: dict) -> bool:
    """只带 usage、choices 为空的帧（include_usage 注入后上游会多发这么一帧）。"""
    if not isinstance(data.get("usage"), dict):
        return False
    return not data.get("choices")


def _parse_sse_frame(raw: bytes):
    """返回 (data 对象或 '[DONE]', is_done)；无法解析时返回 None。"""
    try:
        text = raw.decode("utf-8", errors="ignore")
    except Exception:
        return None
    payloads = []
    for line in text.split("\n"):
        line = line.rstrip("\r")
        if line.startswith("data:"):
            payloads.append(line[5:].strip())
    if not payloads:
        return None
    payload = "\n".join(payloads)
    if payload.strip() == "[DONE]":
        return ("[DONE]", True)
    try:
        return (json.loads(payload), False)
    except json.JSONDecodeError:
        return None


def _prepare_stream_body(body: bytes) -> tuple[bytes, bool]:
    """向上游注入 stream_options.include_usage=true（覆盖客户端显式 false）。

    返回 (发往上游的 body, 是否原样保留所有上游帧)。
    `SENTINEL_INJECT_STREAM_USAGE=0` 时不改动请求且不剥离 usage-only 帧，
    用于不支持 stream_options 的老版本 OpenAI 兼容网关（代价是上游多半
    不返回 usage，用量将按本地估算并标记 usage_source=estimated）。
    """
    if not config.INJECT_STREAM_USAGE:
        return body, True
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return body, False
    if not isinstance(data, dict):
        return body, False
    so = data.get("stream_options")
    want_usage = isinstance(so, dict) and so.get("include_usage") is True
    merged = dict(so) if isinstance(so, dict) else {}
    merged["include_usage"] = True
    data["stream_options"] = merged
    return json.dumps(data).encode("utf-8"), want_usage


# ============================================================
# 估算与工具函数
# ============================================================

_encoder = None
_encoder_tried = False


def _get_encoder():
    global _encoder, _encoder_tried
    if not _encoder_tried:
        _encoder_tried = True
        try:
            import tiktoken  # 可选依赖，缺失或不可用时回退到字符估算
            _encoder = tiktoken.get_encoding("cl100k_base")
        except Exception:
            _encoder = None
    return _encoder


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    enc = _get_encoder()
    if enc is not None:
        try:
            return len(enc.encode(text))
        except Exception:
            pass
    return max(1, math.ceil(len(text) / 4))


def _extract_prompt_text(body: bytes) -> str:
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return ""
    if not isinstance(data, dict):
        return ""
    parts: list[str] = []
    for msg in data.get("messages") or []:
        if isinstance(msg, dict):
            parts.append(_content_to_text(msg.get("content")))
    for key in ("prompt", "input"):
        value = data.get(key)
        if isinstance(value, str):
            parts.append(value)
    return "\n".join(p for p in parts if p)


def _content_to_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                out.append(item["text"])
        return " ".join(out)
    return ""


def _prepare_request_headers(headers: dict) -> dict:
    out = {}
    for k, v in dict(headers).items():
        lk = k.lower()
        if lk in _STRIP_REQUEST_HEADERS or lk.startswith("x-sentinel-"):
            continue
        out[k] = v
    if config.UPSTREAM_API_KEY:
        out["authorization"] = f"Bearer {config.UPSTREAM_API_KEY}"
    else:
        # 没配全局 Key 时必须透传客户端自带的凭证，否则「自带 Key」模式下
        # 每个请求都会因为缺少 authorization 而被上游拒绝。
        client_auth = {k.lower(): v for k, v in dict(headers).items()}.get("authorization")
        if client_auth:
            out["authorization"] = client_auth
    return out


def _filter_response_headers(headers) -> dict:
    return {
        k: v for k, v in dict(headers).items()
        if k.lower() not in _STRIP_RESPONSE_HEADERS
    }


def _get_model(body: bytes) -> str:
    try:
        return json.loads(body).get("model", "")
    except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
        return ""


def _is_stream(body: bytes) -> bool:
    try:
        return json.loads(body).get("stream", False) is True
    except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
        return False


def estimate_request_tokens(body: bytes) -> tuple[int, int]:
    """请求前估算 (输入 token, 输出 token 上限)，供预算预留与 TPM 限流共用。

    输出取 max_tokens/max_completion_tokens，缺省用配置默认值，并以
    RESERVE_MAX_OUTPUT_TOKENS 封顶，避免客户端写天文数字把自己预留爆。
    """
    est_input = estimate_tokens(_extract_prompt_text(body))
    est_output = config.RESERVE_DEFAULT_OUTPUT_TOKENS
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        data = None
    if isinstance(data, dict):
        for key in ("max_completion_tokens", "max_tokens"):
            val = data.get(key)
            if isinstance(val, (int, float)) and val > 0:
                est_output = int(val)
                break
    est_output = min(est_output, config.RESERVE_MAX_OUTPUT_TOKENS)
    return est_input, est_output


def estimate_reservation_micros(body: bytes) -> int:
    """按估算 token × 模型单价计算预留金额；缺价模型预留 0（只查已超限）。"""
    model = _get_model(body)
    if not model:
        return 0
    est_input, est_output = estimate_request_tokens(body)
    return calculate_cost_micros(model, est_input, est_output)
