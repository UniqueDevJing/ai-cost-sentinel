"""配置"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
from collections import Counter
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

logger = logging.getLogger(__name__)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


UPSTREAM_BASE_URL = os.getenv("UPSTREAM_BASE_URL", "https://api.openai.com/v1")
UPSTREAM_API_KEY = os.getenv("UPSTREAM_API_KEY", "")
UPSTREAM_TIMEOUT = float(os.getenv("UPSTREAM_TIMEOUT", "120"))
ADMIN_TOKEN = os.getenv("SENTINEL_ADMIN_TOKEN", "")
WEBHOOK_URL = os.getenv("SENTINEL_WEBHOOK_URL", "")
BUDGET_MODE = os.getenv("SENTINEL_BUDGET_MODE", "notify_only")  # "reject" | "notify_only"
# 同一项目同一阈值的告警冷却窗口（秒），避免告警风暴
ALERT_COOLDOWN = float(os.getenv("SENTINEL_ALERT_COOLDOWN", "3600"))
# Agent 死循环滑窗熔断：默认 60 秒内同一会话完全相同请求超过 5 次触发 429
LOOP_GUARD_LIMIT = int(os.getenv("SENTINEL_LOOP_GUARD_LIMIT", "5"))
LOOP_GUARD_WINDOW = float(os.getenv("SENTINEL_LOOP_GUARD_WINDOW", "60"))
# 数据面匿名放行开关（默认关，fail-closed）：仅在可信内网且明确知晓风险时开启。
# 未配置项目映射又配了上游 Key 时，默认拒绝无有效凭证的请求，防止开放代理刷额度。
ALLOW_ANONYMOUS = _env_bool("SENTINEL_ALLOW_ANONYMOUS", False)

# 价格表外置为 JSON：键为模型名或 provider/model，支持前缀与正则匹配
PRICING_FILE = os.getenv(
    "SENTINEL_PRICING_FILE", str(Path(__file__).with_name("pricing.json"))
)

# 凭证 → project 的服务端映射（项目身份只从凭证解析，不信任客户端自报头）
PROJECTS_FILE = os.getenv("SENTINEL_PROJECTS_FILE", "")
PROJECTS_JSON = os.getenv("SENTINEL_PROJECTS", "")
DEFAULT_PROJECT = "default"
PROJECT_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

MICROS = 1_000_000  # 1 USD = 1_000_000 micro-USD


# ============================================================
# 价格表
# ============================================================

def _parse_price(value) -> tuple[float, float, float]:
    cached = None
    if isinstance(value, dict):
        i, o = value.get("input"), value.get("output")
        cached = value.get("cached_input")
    elif isinstance(value, (list, tuple)) and len(value) == 2:
        i, o = value
    elif isinstance(value, (list, tuple)) and len(value) == 3:
        i, o, cached = value
    else:
        raise ValueError(f"无法解析价格条目: {value!r}")
    i, o = float(i), float(o)
    c = i if cached is None else float(cached)
    if i < 0 or o < 0 or c < 0:
        raise ValueError(f"价格不能为负: {value!r}")
    return (i, o, c)


def load_pricing(path: str | None = None) -> dict:
    """读取价格表 JSON。

    支持三种匹配方式，按顺序生效：精确键 → 前缀（长的优先）→ 正则（按文件顺序）。
    """
    path = path or PRICING_FILE
    exact: dict[str, tuple[float, float]] = {}
    prefixes: list[tuple[str, tuple[float, float]]] = []
    patterns: list[tuple[re.Pattern, tuple[float, float]]] = []
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        logger.error("价格表文件不存在: %s（所有请求将按零成本记录）", path)
        return {"exact": exact, "prefixes": prefixes, "patterns": patterns}
    except (json.JSONDecodeError, OSError) as exc:
        logger.error("价格表文件解析失败: %s (%s)", path, exc)
        return {"exact": exact, "prefixes": prefixes, "patterns": patterns}

    for key, val in (data.get("models") or {}).items():
        try:
            exact[str(key)] = _parse_price(val)
        except (ValueError, TypeError) as exc:
            logger.error("价格表条目 %r 无效，已忽略: %s", key, exc)

    for key, val in (data.get("prefixes") or {}).items():
        try:
            prefixes.append((str(key), _parse_price(val)))
        except (ValueError, TypeError) as exc:
            logger.error("价格表前缀 %r 无效，已忽略: %s", key, exc)
    prefixes.sort(key=lambda kv: -len(kv[0]))

    for item in (data.get("patterns") or []):
        try:
            rx = item.get("regex") or item.get("match")
            patterns.append((re.compile(rx), _parse_price(item)))
        except (ValueError, TypeError, re.error) as exc:
            logger.error("价格表正则条目 %r 无效，已忽略: %s", item, exc)

    return {"exact": exact, "prefixes": prefixes, "patterns": patterns}


_PRICING = load_pricing()

# 向后兼容：只包含精确键，值为 (input, output) 元组。注意不再有 "default" 兜底价。
PRICING: dict[str, tuple[float, float]] = {
    k: (v[0], v[1]) for k, v in _PRICING["exact"].items()
}

# 缺价模型计数（让价格表缺口可见）
_unpriced: Counter = Counter()


def reload_pricing(path: str | None = None) -> dict:
    global _PRICING, PRICING
    _PRICING = load_pricing(path)
    PRICING = {k: (v[0], v[1]) for k, v in _PRICING["exact"].items()}
    return _PRICING


def _candidates(model: str) -> list[str]:
    """provider/model 与 model 两种写法都要能命中。"""
    cands = [model]
    if "/" in model:
        cands.append(model.split("/", 1)[1])
        cands.append(model.rsplit("/", 1)[1])
    return cands


def resolve_price_detail(model: str) -> tuple[float, float, float] | None:
    """返回 (输入单价, 输出单价, 缓存命中单价)，单位 USD / 1M tokens；缺价返回 None。"""
    if not model:
        return None
    table = _PRICING
    for cand in _candidates(model):
        if cand in table["exact"]:
            return table["exact"][cand]
    for cand in _candidates(model):
        for prefix, price in table["prefixes"]:
            if cand.startswith(prefix):
                return price
        for rx, price in table["patterns"]:
            if rx.search(cand):
                return price
    return None


def resolve_price(model: str) -> tuple[float, float] | None:
    """向后兼容：返回 (输入单价, 输出单价)，单位 USD / 1M tokens；缺价返回 None。"""
    detail = resolve_price_detail(model)
    return None if detail is None else (detail[0], detail[1])


def calculate_cost_micros(
    model: str, input_t: int, output_t: int, cached_t: int = 0
) -> int:
    """返回整数 micro-USD（支持 cached_tokens 折扣）。缺价时打 WARNING 并返回 0。"""
    price = resolve_price_detail(model)
    if price is None:
        key = model or "unknown"
        _unpriced[key] += 1
        logger.warning(
            "价格表缺少模型 %r，本次请求按零成本记录（该模型累计 %d 次）", key, _unpriced[key]
        )
        return 0
    in_c, out_c, cached_c = price
    total_in = max(0, int(input_t))
    cached_in = min(total_in, max(0, int(cached_t)))
    uncached_in = total_in - cached_in
    total = (
        Decimal(uncached_in) * Decimal(str(in_c))
        + Decimal(cached_in) * Decimal(str(cached_c))
        + Decimal(max(0, int(output_t))) * Decimal(str(out_c))
    )
    return int(total.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def calculate_cost(model: str, input_t: int, output_t: int) -> float:
    """向后兼容：返回 USD 浮点数（由整数 micro-USD 换算）。"""
    return calculate_cost_micros(model, input_t, output_t) / MICROS


def get_unpriced_stats() -> dict:
    return {"total": sum(_unpriced.values()), "by_model": dict(_unpriced)}


def reset_unpriced_stats() -> None:
    _unpriced.clear()


# ============================================================
# 凭证 → project 映射
# ============================================================

PROJECTS_MAP: dict[str, str] = {}


def reload_projects() -> dict[str, str]:
    """从 SENTINEL_PROJECTS（JSON 字符串）或 SENTINEL_PROJECTS_FILE 加载映射。"""
    global PROJECTS_MAP
    raw = {}
    source = "SENTINEL_PROJECTS"
    if PROJECTS_JSON:
        try:
            raw = json.loads(PROJECTS_JSON)
        except json.JSONDecodeError as exc:
            logger.error("SENTINEL_PROJECTS 不是合法 JSON: %s", exc)
    elif PROJECTS_FILE:
        source = PROJECTS_FILE
        try:
            raw = json.loads(Path(PROJECTS_FILE).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.error("项目映射文件读取失败 %s: %s", PROJECTS_FILE, exc)

    mapping: dict[str, str] = {}
    if isinstance(raw, dict):
        for token, project in raw.items():
            token = str(token).strip()
            project = str(project).strip()
            if not token:
                continue
            if not PROJECT_NAME_RE.match(project):
                logger.error("项目映射中的项目名 %r 非法（%s），已忽略", project, source)
                continue
            mapping[token] = project
    elif raw:
        logger.error("%s 必须是 JSON 对象 {凭证: 项目名}", source)

    PROJECTS_MAP = mapping
    if mapping:
        logger.info("已加载 %d 条凭证→项目映射", len(mapping))
    return mapping


def _extract_credential(headers) -> str:
    get = {k.lower(): v for k, v in dict(headers).items()}.get
    key = get("x-sentinel-key")
    if key:
        return key.strip()
    auth = get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def anonymous_mode() -> bool:
    """当前是否允许无映射凭证的请求进入数据面（读模块当前属性，支持运行时覆盖）。

    - 已配置项目映射：False，凭证必须命中映射。
    - 未配置映射：显式 SENTINEL_ALLOW_ANONYMOUS=1 时为 True；
      未配上游 Key 的 BYOK 模式（客户端自带凭证透传）为 True；
      配了上游 Key 且未显式允许匿名时为 False（fail-closed，防开放代理）。
    """
    if PROJECTS_MAP:
        return False
    if ALLOW_ANONYMOUS:
        return True
    return not UPSTREAM_API_KEY


def resolve_project(headers) -> str | None:
    """从凭证解析 project（读模块当前属性值，不用导入时快照）。

    - 已配置映射：凭证必须命中，否则返回 None（由调用方返回 401）。
    - 未配置映射且匿名模式（显式允许或 BYOK）：退回 default 项目，
      忽略客户端自报的 project 头。
    - 未配置映射、配了上游 Key 且未允许匿名：fail-closed。仅当客户端
      出示的凭证与上游 Key 一致（证明其本就持有该 Key）时放行 default，
      无凭证或任意伪造凭证一律返回 None，避免成为未鉴权开放代理。
    """
    if PROJECTS_MAP:
        token = _extract_credential(headers)
        if not token:
            return None
        return PROJECTS_MAP.get(token)
    if anonymous_mode():
        return DEFAULT_PROJECT
    token = _extract_credential(headers)
    if token and UPSTREAM_API_KEY and hmac.compare_digest(token, UPSTREAM_API_KEY):
        return DEFAULT_PROJECT
    return None


reload_projects()
