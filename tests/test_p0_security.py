"""P0 安全修复测试：数据面默认鉴权、白名单段级匹配、记账幂等。"""

from __future__ import annotations

import sqlite3
import sys
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

PROXY_DIR = Path(__file__).resolve().parent.parent / "sentinel-proxy"
if str(PROXY_DIR) not in sys.path:
    sys.path.insert(0, str(PROXY_DIR))

import config
import main
from proxy import forwarder
from proxy.forwarder import is_allowed_path
from tracker import db as tracker_db


def _set_auth(monkeypatch, *, projects=None, upstream_key="", allow_anonymous=False):
    monkeypatch.setattr(config, "PROJECTS_MAP", projects or {})
    monkeypatch.setattr(config, "UPSTREAM_API_KEY", upstream_key)
    monkeypatch.setattr(config, "ALLOW_ANONYMOUS", allow_anonymous)


# ============================================================
# 1. 数据面默认鉴权
# ============================================================

def test_no_mapping_with_upstream_key_rejects_anonymous(monkeypatch):
    _set_auth(monkeypatch, upstream_key="sk-upstream-secret")
    assert config.anonymous_mode() is False
    assert config.resolve_project({}) is None
    # 任意伪造凭证同样拒绝，不能靠编一个 token 绕过
    assert config.resolve_project({"authorization": "Bearer sk-forged"}) is None
    assert config.resolve_project({"x-sentinel-key": "anything"}) is None


def test_no_mapping_with_upstream_key_accepts_key_holder(monkeypatch):
    _set_auth(monkeypatch, upstream_key="sk-upstream-secret")
    headers = {"authorization": "Bearer sk-upstream-secret"}
    assert config.resolve_project(headers) == "default"


def test_allow_anonymous_explicit_opt_in(monkeypatch):
    _set_auth(monkeypatch, upstream_key="sk-upstream-secret", allow_anonymous=True)
    assert config.anonymous_mode() is True
    assert config.resolve_project({}) == "default"


def test_byok_mode_without_upstream_key_stays_open(monkeypatch):
    _set_auth(monkeypatch, upstream_key="")
    assert config.anonymous_mode() is True
    assert config.resolve_project({}) == "default"
    assert config.resolve_project({"authorization": "Bearer sk-client-own"}) == "default"


def test_project_mapping_still_requires_hit(monkeypatch):
    _set_auth(
        monkeypatch,
        projects={"sk-team-a": "team-a"},
        upstream_key="sk-upstream-secret",
        allow_anonymous=True,  # 配了映射时匿名开关不生效
    )
    assert config.anonymous_mode() is False
    assert config.resolve_project({}) is None
    assert config.resolve_project({"authorization": "Bearer sk-team-a"}) == "team-a"
    assert config.resolve_project({"authorization": "Bearer sk-upstream-secret"}) is None


@pytest.mark.asyncio
async def test_proxy_returns_401_without_credential(monkeypatch):
    _set_auth(monkeypatch, upstream_key="sk-upstream-secret")
    monkeypatch.setattr(config, "BUDGET_MODE", "notify_only")
    forward = AsyncMock()
    with patch("main.forward_request", new=forward):
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r = await client.post(
                "/v1/chat/completions",
                json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
            )
    assert r.status_code == 401
    forward.assert_not_awaited()


@pytest.mark.asyncio
async def test_health_exposes_anonymous_mode(monkeypatch):
    _set_auth(monkeypatch, upstream_key="sk-upstream-secret")
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.get("/sentinel/health")
    assert r.status_code == 200
    assert r.json()["anonymous_mode"] is False
    assert r.json()["version"] == "0.6.0"


# ============================================================
# 2. 白名单段级精确匹配
# ============================================================

@pytest.mark.parametrize(
    "path",
    [
        "chat/completions",
        "/chat/completions",
        "completions",
        "embeddings",
        "models",
        "models/gpt-4o",
        "images",
        "images/generations",
        "moderations",
    ],
)
def test_allowed_paths(path):
    assert is_allowed_path(path) is True


@pytest.mark.parametrize(
    "path",
    [
        "chatXYZ",
        "embeddingsXYZ",
        "chat",
        "chat/completionsXYZ",
        "models/../../admin",
        "models/../admin",
        "models/./gpt-4o",
        "models//gpt-4o",
        "models\\gpt-4o",
        "..\\admin",
        "models/%2e%2e/admin",
        "models%2fgpt-4o",
        "",
        "/",
        "admin",
        "files",
    ],
)
def test_rejected_paths(path):
    assert is_allowed_path(path) is False


# ============================================================
# 3. 记账幂等
# ============================================================

@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    db_file = tmp_path / "p0.db"
    monkeypatch.setattr(tracker_db, "DB_PATH", db_file)
    tracker_db._pool = None
    yield db_file
    tracker_db._pool = None


@pytest.mark.asyncio
async def test_log_call_idempotent_on_request_id(temp_db):
    await tracker_db.init_db()
    for _ in range(3):
        await tracker_db.log_call(
            model="gpt-4o", endpoint="/chat/completions", input_tokens=10,
            output_tokens=5, cost_micros=100, project="p",
            request_id="dup-request-id", status_code=200,
        )
    rows = await tracker_db.get_recent_calls(limit=10, project="p")
    assert len(rows) == 1
    assert rows[0]["cost_micros"] == 100


@pytest.mark.asyncio
async def test_empty_request_id_not_constrained(temp_db):
    await tracker_db.init_db()
    for _ in range(2):
        await tracker_db.log_call(
            model="gpt-4o", endpoint="/chat/completions", cost_micros=1,
            project="p", request_id="", status_code=200,
        )
    rows = await tracker_db.get_recent_calls(limit=10, project="p")
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_migration_dedupes_history_keeping_min_id(temp_db):
    conn = sqlite3.connect(temp_db)
    conn.execute(
        """CREATE TABLE calls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id TEXT NOT NULL DEFAULT '',
            project TEXT NOT NULL DEFAULT 'default',
            model TEXT NOT NULL,
            endpoint TEXT NOT NULL,
            input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            cost_usd REAL NOT NULL DEFAULT 0.0,
            latency_ms INTEGER NOT NULL DEFAULT 0,
            status_code INTEGER NOT NULL DEFAULT 0,
            error_msg TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    conn.executemany(
        "INSERT INTO calls (request_id, project, model, endpoint, cost_usd) VALUES (?,?,?,?,?)",
        [
            ("dup", "p", "gpt-4o", "/v1", 0.001),
            ("dup", "p", "gpt-4o", "/v1", 0.001),
            ("dup", "p", "gpt-4o", "/v1", 0.001),
            ("solo", "p", "gpt-4o", "/v1", 0.002),
            ("", "p", "gpt-4o", "/v1", 0.003),
            ("", "p", "gpt-4o", "/v1", 0.003),
        ],
    )
    conn.execute("CREATE TABLE budgets (project TEXT PRIMARY KEY, daily_limit REAL, monthly_limit REAL)")
    conn.commit()
    conn.close()

    await tracker_db.init_db()

    conn = sqlite3.connect(temp_db)
    rows = conn.execute("SELECT id, request_id FROM calls ORDER BY id").fetchall()
    index = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_calls_request_id_unique'"
    ).fetchone()
    conn.close()
    assert [r[1] for r in rows] == ["dup", "solo", "", ""]
    assert rows[0][0] == 1  # 保留最小 id
    assert index is not None


@pytest.mark.asyncio
async def test_forward_request_id_is_full_uuid(temp_db, monkeypatch):
    await tracker_db.init_db()
    fake_resp = httpx.Response(
        200,
        content=b'{"model":"gpt-4o-mini","usage":{"prompt_tokens":1,"completion_tokens":1}}',
        headers={"content-type": "application/json"},
    )
    mock_client = AsyncMock()
    mock_client.request = AsyncMock(return_value=fake_resp)
    monkeypatch.setattr(forwarder, "_get_client", lambda: mock_client)

    res = await forwarder.forward_request(
        method="POST",
        path="/chat/completions",
        headers={},
        body=b'{"model":"gpt-4o-mini","messages":[]}',
    )
    assert len(res["request_id"]) == 36
    uuid.UUID(res["request_id"])  # 可解析为完整 uuid
