"""配置"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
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


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    """带范围校验的浮点环境变量：非法/越界时打 ERROR 并回退默认值，不带病启动。"""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw)
    except ValueError:
        logger.error("%s=%r 不是合法数字，回退默认值 %s", name, raw, default)
        return default
    if not math.isfinite(val) or not (lo <= val <= hi):
        logger.error("%s=%r 超出合法范围 [%s, %s]，回退默认值 %s", name, raw, lo, hi, default)
        return default
    return val


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw)
    except ValueError:
        logger.error("%s=%r 不是合法整数，回退默认值 %s", name, raw, default)
        return default
    if not (lo <= val <= hi):
        logger.error("%s=%r 超出合法范围 [%s, %s]，回退默认值 %s", name, raw, lo, hi, default)
        return default
    return val


UPSTREAM_BASE_URL = os.getenv("UPSTREAM_BASE_URL", "https://api.openai.com/v1")
UPSTREAM_API_KEY = os.getenv("UPSTREAM_API_KEY", "")
UPSTREAM_TIMEOUT = _env_float("UPSTREAM_TIMEOUT", 120.0, 1.0, 3600.0)
# 是否向流式请求注入 stream_options.include_usage=true；老网关不认该字段时设 0 关闭注入
INJECT_STREAM_USAGE = _env_bool("SENTINEL_INJECT_STREAM_USAGE", True)
ADMIN_TOKEN = os.getenv("SENTINEL_ADMIN_TOKEN", "")
WEBHOOK_URL = os.getenv("SENTINEL_WEBHOOK_URL", "")
_BUDGET_MODE_RAW = os.getenv("SENTINEL_BUDGET_MODE", "notify_only").strip().lower()
if _BUDGET_MODE_RAW not in ("notify_only", "reject"):
    logger.error("SENTINEL_BUDGET_MODE=%r 非法（notify_only|reject），回退 notify_only", _BUDGET_MODE_RAW)
    _BUDGET_MODE_RAW = "notify_only"
BUDGET_MODE = _BUDGET_MODE_RAW
# 同一项目同一阈值的告警冷却窗口（秒），避免告警风暴
ALERT_COOLDOWN = _env_float("SENTINEL_ALERT_COOLDOWN", 3600.0, 0.0, 7 * 24 * 3600.0)
# Agent 死循环滑窗熔断：默认 60 秒内同一会话完全相同请求超过 5 次触发 429
LOOP_GUARD_LIMIT = _env_int("SENTINEL_LOOP_GUARD_LIMIT", 5, 0, 100000)
LOOP_GUARD_WINDOW = _env_float("SENTINEL_LOOP_GUARD_WINDOW", 60.0, 1.0, 86400.0)
# 日/月预算切日时区（created_at 仍以 UTC 存储，聚合时按此时区划界）
TIMEZONE = os.getenv("SENTINEL_TIMEZONE", "Asia/Shanghai").strip() or "Asia/Shanghai"
# 预算预留（仅 reject 模式）：预留 TTL 防进程崩溃泄漏；无 max_tokens 时的输出估算
RESERVATION_TTL = _env_float("SENTINEL_RESERVATION_TTL", 1800.0, 60.0, 86400.0)
RESERVE_DEFAULT_OUTPUT_TOKENS = _env_int("SENTINEL_RESERVE_DEFAULT_OUTPUT_TOKENS", 1024, 0, 1_000_000)
RESERVE_MAX_OUTPUT_TOKENS = _env_int("SENTINEL_RESERVE_MAX_OUTPUT_TOKENS", 32768, 0, 10_000_000)
# project 级限流（0 = 不限；单进程内存滑窗，多进程部署不共享计数）
RATE_LIMIT_RPM = _env_int("SENTINEL_RATE_LIMIT_RPM", 0, 0, 10_000_000)
RATE_LIMIT_TPM = _env_int("SENTINEL_RATE_LIMIT_TPM", 0, 0, 10_000_000_000)
RATE_LIMIT_CONCURRENCY = _env_int("SENTINEL_RATE_LIMIT_CONCURRENCY", 0, 0, 100000)
# 按项目覆盖：JSON {"项目名": {"rpm": 60, "tpm": 100000, "concurrency": 4}}
RATE_LIMITS_JSON = os.getenv("SENTINEL_RATE_LIMITS", "")
# 原始 calls 保留期（天）：0 = 永不删除（默认）；>0 时启动与手动重建时
# 先生成 daily_rollups 再删除超期原始行，聚合数据不丢
RETENTION_DAYS = _env_int("SENTINEL_RETENTION_DAYS", 0, 0, 3650)


def _parse_alert_thresholds(raw: str) -> tuple[int, ...]:
    """解析多阈值告警百分比，如 "50,80,100"；非法回退默认并打 ERROR。"""
    vals = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            v = int(part)
        except ValueError:
            logger.error("SENTINEL_ALERT_THRESHOLDS=%r 非法，回退 50,80,100", raw)
            return (50, 80, 100)
        if not 1 <= v <= 1000:
            logger.error("SENTINEL_ALERT_THRESHOLDS=%r 超出 [1,1000]，回退 50,80,100", raw)
            return (50, 80, 100)
        vals.append(v)
    return tuple(sorted(set(vals))) or (50, 80, 100)


ALERT_THRESHOLDS = _parse_alert_thresholds(os.getenv("SENTINEL_ALERT_THRESHOLDS", "50,80,100"))
# 数据面匿名放行开关（默认关，fail-closed）：仅在可信内网且明确知晓风险时开启。
# 未配置项目映射又配了上游 Key 时，默认拒绝无有效凭证的请求，防止开放代理刷额度。
ALLOW_ANONYMOUS = _env_bool("SENTINEL_ALLOW_ANONYMOUS", False)

# 价格表外置为 JSON：键为模型名或 provider/model，支持前缀与正则匹配
_DEFAULT_PRICING_FILE = str(Path(__file__).with_name("pricing.json"))
# 兼容 compose/env 里写成 SENTINEL_PRICING_FILE= 的空值：空串曾把路径变成 "."
# 导致价格表加载失败、所有调用按零成本记录。
PRICING_FILE = (os.getenv("SENTINEL_PRICING_FILE") or "").strip() or _DEFAULT_PRICING_FILE

# 凭证 → project 的服务端映射（项目身份只从凭证解析，不信任客户端自报头）
PROJECTS_FILE = os.getenv("SENTINEL_PROJECTS_FILE", "")
PROJECTS_JSON = os.getenv("SENTINEL_PROJECTS", "")
DEFAULT_PROJECT = "default"
PROJECT_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

MICROS = 1_000_000  # 1 USD = 1_000_000 micro-USD


# ============================================================
# 价格表
# ============================================================

def _price_num(value, field: str) -> float:
    val = float(value)
    if not math.isfinite(val) or val < 0:
        raise ValueError(f"价格字段 {field} 非法: {value!r}")
    return val


def _parse_price_entry(value) -> dict:
    """解析价格条目为结构化 dict。

    dict 形式支持 input/output/cached_input/cache_creation 与 tiers
    （[{min_input_tokens, input, output, cached_input?, cache_creation?}]，
    输入量达到阈值时整单按该档计价，取命中的最高档）。
    list/tuple 形式兼容旧写法 [input, output] / [input, output, cached]。
    cached_input 缺省 = input（无折扣）；cache_creation 缺省 = input。
    """
    tiers_raw = []
    if isinstance(value, dict):
        i, o = value.get("input"), value.get("output")
        cached = value.get("cached_input")
        creation = value.get("cache_creation")
        tiers_raw = value.get("tiers") or []
    elif isinstance(value, (list, tuple)) and len(value) in (2, 3):
        i, o = value[0], value[1]
        cached = value[2] if len(value) == 3 else None
        creation = None
    else:
        raise ValueError(f"无法解析价格条目: {value!r}")
    entry = {
        "input": _price_num(i, "input"),
        "output": _price_num(o, "output"),
        "cached_input": _price_num(i if cached is None else cached, "cached_input"),
        "cache_creation": _price_num(i if creation is None else creation, "cache_creation"),
        "tiers": [],
    }
    for tier in tiers_raw:
        if not isinstance(tier, dict):
            raise TypeError(f"tier 条目非法: {tier!r}")
        threshold = tier.get("min_input_tokens", tier.get("threshold_tokens"))
        if threshold is None or int(threshold) < 0:
            raise ValueError(f"tier 缺少合法 min_input_tokens: {tier!r}")
        t_in = tier.get("input", entry["input"])
        entry["tiers"].append({
            "min_input_tokens": int(threshold),
            "input": _price_num(t_in, "tier.input"),
            "output": _price_num(tier.get("output", entry["output"]), "tier.output"),
            "cached_input": _price_num(tier.get("cached_input", t_in), "tier.cached_input"),
            "cache_creation": _price_num(tier.get("cache_creation", t_in), "tier.cache_creation"),
        })
    entry["tiers"].sort(key=lambda t: t["min_input_tokens"])
    return entry


def _parse_price(value) -> tuple[float, float, float]:
    e = _parse_price_entry(value)
    return (e["input"], e["output"], e["cached_input"])


def load_pricing(path: str | None = None) -> dict:
    """读取价格表 JSON。

    匹配顺序：overrides 精确键 → models 精确键 → prefixes（长的优先）→ patterns。
    overrides 是人工定价，同步脚本不得覆盖（见 scripts/sync_litellm_pricing.py）。
    """
    path = (path or "").strip() or PRICING_FILE
    exact: dict[str, dict] = {}
    prefixes: list[tuple[str, dict]] = []
    patterns: list[tuple[re.Pattern, dict]] = []
    empty = {"exact": exact, "prefixes": prefixes, "patterns": patterns, "version": "none"}
    try:
        raw_text = Path(path).read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except FileNotFoundError:
        logger.error("价格表文件不存在: %s（所有请求将按零成本记录）", path)
        return empty
    except (json.JSONDecodeError, OSError) as exc:
        logger.error("价格表文件解析失败: %s (%s)", path, exc)
        return empty

    for section in ("models", "overrides"):  # overrides 后写，覆盖同名 models
        for key, val in (data.get(section) or {}).items():
            try:
                exact[str(key)] = _parse_price_entry(val)
            except (ValueError, TypeError) as exc:
                logger.error("价格表条目 %r 无效，已忽略: %s", key, exc)

    for key, val in (data.get("prefixes") or {}).items():
        try:
            prefixes.append((str(key), _parse_price_entry(val)))
        except (ValueError, TypeError) as exc:
            logger.error("价格表前缀 %r 无效，已忽略: %s", key, exc)
    prefixes.sort(key=lambda kv: -len(kv[0]))

    for item in (data.get("patterns") or []):
        try:
            rx = item.get("regex") or item.get("match")
            patterns.append((re.compile(rx), _parse_price_entry(item)))
        except (ValueError, TypeError, re.error) as exc:
            logger.error("价格表正则条目 %r 无效，已忽略: %s", item, exc)

    # pricing_version：优先 _meta.version/synced_at，否则文件内容哈希。
    # 记账时固化到 calls，事后可追溯每笔成本用的哪版价格表。
    meta = data.get("_meta") or {}
    version = str(meta.get("version") or meta.get("synced_at") or "").strip()
    if not version:
        version = "sha256:" + hashlib.sha256(raw_text.encode("utf-8")).hexdigest()[:12]
    return {"exact": exact, "prefixes": prefixes, "patterns": patterns, "version": version}


_PRICING = load_pricing()


def pricing_version() -> str:
    return str(_PRICING.get("version") or "none")


def pricing_entry_count(table: dict | None = None) -> int:
    """当前生效的价格规则数（精确键 + 前缀 + 正则）；0 表示价格表完全不可用。"""
    table = _PRICING if table is None else table
    return len(table.get("exact") or {}) + len(table.get("prefixes") or []) + len(
        table.get("patterns") or []
    )

# 向后兼容：只包含精确键，值为 (input, output) 元组。注意不再有 "default" 兜底价。
PRICING: dict[str, tuple[float, float]] = {
    k: (v["input"], v["output"]) for k, v in _PRICING["exact"].items()
}


# 缺价模型计数（让价格表缺口可见）
_unpriced: Counter = Counter()


def reload_pricing(path: str | None = None) -> dict:
    global _PRICING, PRICING
    _PRICING = load_pricing(path)
    PRICING = {k: (v["input"], v["output"]) for k, v in _PRICING["exact"].items()}
    return _PRICING


def _candidates(model: str) -> list[str]:
    """provider/model 与 model 两种写法都要能命中。"""
    cands = [model]
    if "/" in model:
        cands.append(model.split("/", 1)[1])
        cands.append(model.rsplit("/", 1)[1])
    return cands


def resolve_price_entry(model: str) -> dict | None:
    """返回结构化价格条目（含 cached_input/cache_creation/tiers），缺价返回 None。"""
    if not model:
        return None
    table = _PRICING
    for cand in _candidates(model):
        if cand in table["exact"]:
            return table["exact"][cand]
    for cand in _candidates(model):
        for prefix, entry in table["prefixes"]:
            if cand.startswith(prefix):
                return entry
        for rx, entry in table["patterns"]:
            if rx.search(cand):
                return entry
    return None


def _tier_for(entry: dict, input_t: int) -> dict:
    chosen = entry
    for tier in entry.get("tiers") or []:
        if input_t >= tier["min_input_tokens"]:
            chosen = tier
    return chosen


def resolve_price_detail(model: str) -> tuple[float, float, float] | None:
    """返回 (输入单价, 输出单价, 缓存命中单价)，单位 USD / 1M tokens；缺价返回 None。"""
    entry = resolve_price_entry(model)
    if entry is None:
        return None
    return (entry["input"], entry["output"], entry["cached_input"])


def resolve_price(model: str) -> tuple[float, float] | None:
    """向后兼容：返回 (输入单价, 输出单价)，单位 USD / 1M tokens；缺价返回 None。"""
    detail = resolve_price_detail(model)
    return None if detail is None else (detail[0], detail[1])


def calculate_cost_micros(
    model: str,
    input_t: int,
    output_t: int,
    cached_t: int = 0,
    cache_creation_t: int = 0,
) -> int:
    """返回整数 micro-USD。缺价时打 WARNING 并返回 0。

    口径：input_t 为总输入（含 cached 与 cache_creation，OpenAI 风格）；
    cached 按 cached_input 价、cache_creation 按 cache_creation 价、
    其余按 input 价；tiers 按总输入量选档后整单计价。
    """
    return calculate_cost_breakdown(model, input_t, output_t, cached_t, cache_creation_t)[
        "total_micros"
    ]


def calculate_cost_breakdown(
    model: str,
    input_t: int,
    output_t: int,
    cached_t: int = 0,
    cache_creation_t: int = 0,
) -> dict:
    """分桶成本（micro-USD）：uncached_input/cached_input/cache_creation/output。

    分项各自四舍五入，total 为分项之和，保证分桶与总额可对账；
    与旧 calculate_cost_micros 的整单舍入最多差 2 micros。
    缺价时 priced=False、分项为 0 并计数告警（不静默兜底价）。
    """
    entry = resolve_price_entry(model)
    buckets = {"uncached_input": 0, "cached_input": 0, "cache_creation": 0, "output": 0}
    if entry is None:
        key = model or "unknown"
        _unpriced[key] += 1
        logger.warning(
            "价格表缺少模型 %r，本次请求按零成本记录（该模型累计 %d 次）", key, _unpriced[key]
        )
        return {**buckets, "total_micros": 0, "priced": False,
                "pricing_version": pricing_version()}
    total_in = max(0, int(input_t))
    price = _tier_for(entry, total_in)
    cached_in = min(total_in, max(0, int(cached_t)))
    creation_in = min(total_in - cached_in, max(0, int(cache_creation_t)))
    uncached_in = total_in - cached_in - creation_in
    for name, tokens, unit in (
        ("uncached_input", uncached_in, price["input"]),
        ("cached_input", cached_in, price["cached_input"]),
        ("cache_creation", creation_in, price["cache_creation"]),
        ("output", max(0, int(output_t)), price["output"]),
    ):
        buckets[name] = int(
            (Decimal(tokens) * Decimal(str(unit))).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
    return {**buckets, "total_micros": sum(buckets.values()), "priced": True,
            "pricing_version": pricing_version()}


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


def get_timezone():
    """解析 SENTINEL_TIMEZONE；非法时区打 ERROR 并回退 UTC（不静默用错时区切日）。"""
    from datetime import timezone
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        return ZoneInfo(TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        logger.error("SENTINEL_TIMEZONE=%r 不是合法 IANA 时区，回退 UTC", TIMEZONE)
        return timezone.utc  # noqa: UP017


def rate_limits_for(project: str) -> dict:
    """project 级限流配置：全局默认 + SENTINEL_RATE_LIMITS 按项目覆盖。0 = 不限。"""
    limits = {
        "rpm": RATE_LIMIT_RPM,
        "tpm": RATE_LIMIT_TPM,
        "concurrency": RATE_LIMIT_CONCURRENCY,
    }
    if RATE_LIMITS_JSON:
        try:
            raw = json.loads(RATE_LIMITS_JSON)
        except json.JSONDecodeError as exc:
            logger.error("SENTINEL_RATE_LIMITS 不是合法 JSON: %s", exc)
            return limits
        override = raw.get(project) if isinstance(raw, dict) else None
        if isinstance(override, dict):
            for key in limits:
                val = override.get(key)
                if isinstance(val, (int, float)) and val >= 0:
                    limits[key] = int(val)
                elif val is not None:
                    logger.error("SENTINEL_RATE_LIMITS[%r][%r]=%r 非法，已忽略", project, key, val)
    return limits
