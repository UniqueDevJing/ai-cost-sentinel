"""
针对安全与正确性修复的测试（全部离线，使用 httpx MockTransport）。

覆盖：真正的流式转发、流式 usage 解析（含跨 chunk 边界）、usage 注入/剥离、
估算用量标记、管理面鉴权、伪造 project 头无效、超预算被拒、响应保真、
价格表外置与缺价可见、整数金额迁移、告警去重。
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "sentinel-proxy"))

import config  # noqa: E402
import tracker.db as dbmod  # noqa: E402
import proxy.forwarder as forwarder  # noqa: E402
import alerter.budget as alerter  # noqa: E402


# ============================================================
# fixtures
# ============================================================

@pytest.fixture
def temp_db():
    tempdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    db_path = os.path.join(tempdir.name, "test.db")
    original = str(dbmod.DB_PATH)
    dbmod.DB_PATH = db_path
    dbmod._pool = None
    yield db_path
    dbmod.DB_PATH = original
    dbmod._pool = None


@pytest.fixture
def no_tiktoken(monkeypatch):
    """强制走字符估算，避免测试依赖网络下载 BPE。"""
    monkeypatch.setattr(forwarder, "_encoder_tried", True, raising=False)
    monkeypatch.setattr(forwarder, "_encoder", None, raising=False)


def sse(*frames: bytes) -> bytes:
    return b"".join(frames)


def chunk_frame(obj: dict) -> bytes:
    return b"data: " + json.dumps(obj).encode() + b"\n\n"


DONE = b"data: [DONE]\n\n"


def mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def drain(generator) -> bytes:
    out = b""
    async for chunk in generator:
        out += chunk
    return out


# ============================================================
# 1. 真正的流式：边收边发
# ============================================================

class TestStreaming:

    @pytest.mark.asyncio
    async def test_stream_yields_before_upstream_finishes(self, temp_db, monkeypatch):
        await dbmod.init_db()
        produced: list[int] = []

        async def upstream():
            for i in range(3):
                produced.append(i)
                yield chunk_frame({"model": "gpt-4o", "choices": [{"delta": {"content": str(i)}}]})
                await asyncio.sleep(0)
            produced.append(99)
            yield DONE

        client = mock_client(lambda req: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=upstream()))
        monkeypatch.setattr(forwarder, "_get_client", lambda: client)

        body = json.dumps({"model": "gpt-4o", "stream": True}).encode()
        result = await forwarder.forward_request("POST", "/chat/completions", {}, body)

        assert result["is_stream"] is True
        gen = result["stream"]
        first = await gen.__anext__()
        assert first.startswith(b"data: ")
        # 关键断言：拿到第一块时上游只生产了第一块 —— 不是先攒完再一次性吐出
        assert produced == [0]

        rest = await drain(gen)
        assert produced == [0, 1, 2, 99]
        assert b"data: [DONE]" in first + rest
        await client.aclose()

    @pytest.mark.asyncio
    async def test_stream_usage_across_chunk_boundary(self, temp_db, monkeypatch):
        """usage 帧被 chunk 边界切断时也必须能解析出来。"""
        await dbmod.init_db()
        usage_frame = chunk_frame({
            "model": "gpt-4o",
            "choices": [],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7},
        })
        cut = len(usage_frame) // 2
        chunks = [
            chunk_frame({"model": "gpt-4o", "choices": [{"delta": {"content": "he"}}]}),
            usage_frame[:cut],          # 帧被切断
            usage_frame[cut:],
            DONE,
        ]

        async def upstream():
            for c in chunks:
                yield c

        client = mock_client(lambda req: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=upstream()))
        monkeypatch.setattr(forwarder, "_get_client", lambda: client)

        body = json.dumps({
            "model": "gpt-4o", "stream": True,
            "stream_options": {"include_usage": True},
            "messages": [{"role": "user", "content": "hello"}],
        }).encode()
        result = await forwarder.forward_request("POST", "/chat/completions", {}, body)
        forwarded = await drain(result["stream"])
        await client.aclose()

        assert forwarded == b"".join(chunks)  # 客户端请求了 usage，原样透传

        calls = await dbmod.get_recent_calls(limit=5)
        row = calls[0]
        assert row["input_tokens"] == 11
        assert row["output_tokens"] == 7
        assert row["usage_source"] == "upstream"
        # 11 * $2.50 + 7 * $10.00 = 97.5 micro-USD -> 四舍五入为整数
        assert row["cost_micros"] == 98
        assert isinstance(row["cost_micros"], int)

    @pytest.mark.asyncio
    async def test_usage_only_chunk_stripped_when_client_did_not_ask(self, temp_db, monkeypatch):
        await dbmod.init_db()
        content_frame = chunk_frame({"model": "gpt-4o", "choices": [{"delta": {"content": "hi"}}]})
        usage_frame = chunk_frame({
            "model": "gpt-4o", "choices": [],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
        })

        async def upstream():
            for c in (content_frame, usage_frame, DONE):
                yield c

        client = mock_client(lambda req: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=upstream()))
        monkeypatch.setattr(forwarder, "_get_client", lambda: client)

        body = json.dumps({"model": "gpt-4o", "stream": True}).encode()
        result = await forwarder.forward_request("POST", "/chat/completions", {}, body)
        forwarded = await drain(result["stream"])
        await client.aclose()

        assert forwarded == content_frame + DONE
        assert b'"usage"' not in forwarded
        # 但服务端仍然记到了真实用量
        row = (await dbmod.get_recent_calls(limit=1))[0]
        assert row["input_tokens"] == 5
        assert row["usage_source"] == "upstream"

    @pytest.mark.asyncio
    async def test_include_usage_always_injected(self, temp_db, monkeypatch):
        await dbmod.init_db()
        seen = {}

        def handler(req):
            seen["body"] = json.loads(req.content)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"data: [DONE]\n\n")

        client = mock_client(handler)
        monkeypatch.setattr(forwarder, "_get_client", lambda: client)

        # 客户端显式传 false，也必须被覆盖
        body = json.dumps({
            "model": "gpt-4o", "stream": True,
            "stream_options": {"include_usage": False},
        }).encode()
        result = await forwarder.forward_request("POST", "/chat/completions", {}, body)
        await drain(result["stream"])
        await client.aclose()

        assert seen["body"]["stream_options"]["include_usage"] is True

    @pytest.mark.asyncio
    async def test_missing_usage_is_estimated_and_flagged(self, temp_db, monkeypatch, no_tiktoken):
        await dbmod.init_db()

        async def upstream():
            yield chunk_frame({"model": "gpt-4o", "choices": [{"delta": {"content": "hello world"}}]})
            yield DONE

        client = mock_client(lambda req: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=upstream()))
        monkeypatch.setattr(forwarder, "_get_client", lambda: client)

        body = json.dumps({
            "model": "gpt-4o", "stream": True,
            "messages": [{"role": "user", "content": "say hello"}],
        }).encode()
        result = await forwarder.forward_request("POST", "/chat/completions", {}, body)
        await drain(result["stream"])
        await client.aclose()

        row = (await dbmod.get_recent_calls(limit=1))[0]
        assert row["usage_source"] == "estimated"   # 估算值绝不伪装成真实用量
        assert row["input_tokens"] > 0
        assert row["output_tokens"] > 0

    @pytest.mark.asyncio
    async def test_sentinel_headers_stripped_upstream(self, temp_db, monkeypatch):
        await dbmod.init_db()
        seen = {}

        def handler(req):
            seen["headers"] = dict(req.headers)
            return httpx.Response(200, json={"model": "gpt-4o", "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

        client = mock_client(handler)
        monkeypatch.setattr(forwarder, "_get_client", lambda: client)

        await forwarder.forward_request(
            "POST", "/chat/completions",
            {"x-sentinel-project": "evil", "x-sentinel-key": "secret", "content-type": "application/json"},
            json.dumps({"model": "gpt-4o"}).encode(),
        )
        await client.aclose()

        assert not any(k.lower().startswith("x-sentinel-") for k in seen["headers"])


# ============================================================
# 2. 响应保真
# ============================================================

class TestFidelity:

    @pytest.mark.asyncio
    async def test_upstream_content_type_preserved(self, temp_db, monkeypatch):
        await dbmod.init_db()
        client = mock_client(lambda req: httpx.Response(
            200, headers={"content-type": "image/png"}, content=b"\x89PNG\r\n"))
        monkeypatch.setattr(forwarder, "_get_client", lambda: client)

        result = await forwarder.forward_request(
            "POST", "/images/generations", {}, json.dumps({"model": "gpt-4o"}).encode())
        await client.aclose()

        assert result["headers"]["content-type"] == "image/png"
        assert result["body"] == b"\x89PNG\r\n"

    @pytest.mark.asyncio
    async def test_502_does_not_leak_upstream_details(self, temp_db, monkeypatch):
        await dbmod.init_db()

        def handler(req):
            raise httpx.ConnectError("connection refused to https://internal-upstream.example/v1")

        client = mock_client(handler)
        monkeypatch.setattr(forwarder, "_get_client", lambda: client)

        result = await forwarder.forward_request(
            "POST", "/chat/completions", {}, json.dumps({"model": "gpt-4o"}).encode())
        await client.aclose()

        assert result["status_code"] == 502
        assert b"internal-upstream" not in result["body"]
        assert json.loads(result["body"])["error"] == "上游请求失败"


# ============================================================
# 3. 管理面鉴权 / 项目身份 / 预算硬限（走 FastAPI TestClient）
# ============================================================

@pytest.fixture
def app_client(temp_db, monkeypatch):
    from fastapi.testclient import TestClient
    import main

    monkeypatch.setattr(config, "ADMIN_TOKEN", "")
    monkeypatch.setattr(config, "BUDGET_MODE", "notify_only")
    monkeypatch.setattr(config, "PROJECTS_MAP", {})
    monkeypatch.setattr(config, "WEBHOOK_URL", "")
    with TestClient(main.app) as client:
        yield client


class TestAdminAuth:

    def test_admin_endpoints_403_without_token(self, app_client):
        for url in (
            "/sentinel/stats",
            "/sentinel/calls",
            "/sentinel/budget",
            "/sentinel/export/csv",
            "/sentinel/compare",
        ):
            resp = app_client.get(url)
            assert resp.status_code == 403, url

    def test_set_budget_403_without_token(self, app_client):
        resp = app_client.post("/sentinel/budget", params={"project": "x", "daily": 1, "monthly": 2})
        assert resp.status_code == 403

    def test_admin_with_token(self, app_client, monkeypatch):
        monkeypatch.setattr(config, "ADMIN_TOKEN", "s3cret")
        assert app_client.get("/sentinel/stats").status_code == 403
        assert app_client.get("/sentinel/stats", headers={"Authorization": "Bearer wrong"}).status_code == 403
        ok = app_client.get("/sentinel/stats", headers={"Authorization": "Bearer s3cret"})
        assert ok.status_code == 200
        assert "by_model" in ok.json()

    def test_health_is_public(self, app_client):
        resp = app_client.get("/sentinel/health")
        assert resp.status_code == 200
        assert resp.json()["admin_auth"] is False


class TestProjectIdentity:

    def _patch_upstream(self, monkeypatch):
        client = mock_client(lambda req: httpx.Response(
            200, json={"model": "gpt-4o", "usage": {"prompt_tokens": 1, "completion_tokens": 1}}))
        monkeypatch.setattr(forwarder, "_get_client", lambda: client)
        return client

    def _calls(self, app_client, monkeypatch):
        monkeypatch.setattr(config, "ADMIN_TOKEN", "t")
        return app_client.get(
            "/sentinel/calls", headers={"Authorization": "Bearer t"}
        ).json()["calls"]

    def test_forged_project_header_ignored_without_mapping(self, app_client, monkeypatch):
        self._patch_upstream(monkeypatch)
        resp = app_client.post(
            "/v1/chat/completions",
            json={"model": "gpt-4o"},
            headers={"x-sentinel-project": "victim-project"},
        )
        assert resp.status_code == 200
        calls = self._calls(app_client, monkeypatch)
        assert calls[0]["project"] == "default"

    def test_project_comes_from_credential(self, app_client, monkeypatch):
        monkeypatch.setattr(config, "PROJECTS_MAP", {"tok-a": "team-a"})
        self._patch_upstream(monkeypatch)
        resp = app_client.post(
            "/v1/chat/completions",
            json={"model": "gpt-4o"},
            headers={"x-sentinel-project": "victim-project", "Authorization": "Bearer tok-a"},
        )
        assert resp.status_code == 200
        calls = self._calls(app_client, monkeypatch)
        assert calls[0]["project"] == "team-a"

    def test_unknown_credential_rejected(self, app_client, monkeypatch):
        monkeypatch.setattr(config, "PROJECTS_MAP", {"tok-a": "team-a"})
        self._patch_upstream(monkeypatch)
        resp = app_client.post(
            "/v1/chat/completions",
            json={"model": "gpt-4o"},
            headers={"Authorization": "Bearer nope"},
        )
        assert resp.status_code == 401


class TestBudgetHardLimit:

    def test_over_budget_rejected_with_422(self, app_client, monkeypatch, temp_db):
        monkeypatch.setattr(config, "BUDGET_MODE", "reject")
        client = mock_client(lambda req: httpx.Response(
            200, json={"model": "gpt-4o", "usage": {"prompt_tokens": 1, "completion_tokens": 1}}))
        monkeypatch.setattr(forwarder, "_get_client", lambda: client)

        # 直接写库把 default 项目的当日花费顶到预算之上
        conn = sqlite3.connect(temp_db)
        conn.execute(
            "INSERT INTO budgets (project, daily_limit, monthly_limit,"
            " daily_limit_micros, monthly_limit_micros) VALUES ('default', 0.000001, 0.000001, 1, 1)"
        )
        conn.execute(
            "INSERT INTO calls (request_id, project, model, endpoint, cost_micros, status_code)"
            " VALUES ('seed', 'default', 'gpt-4o', '/chat/completions', 12500000, 200)"
        )
        conn.commit()
        conn.close()

        resp = app_client.post("/v1/chat/completions", json={"model": "gpt-4o"})
        assert resp.status_code == 422
        body = resp.json()
        assert body["reason"] == "budget_exceeded"
        assert "预算" in body["error"]

    def test_under_budget_allowed(self, app_client, monkeypatch):
        monkeypatch.setattr(config, "BUDGET_MODE", "reject")
        client = mock_client(lambda req: httpx.Response(
            200, json={"model": "gpt-4o", "usage": {"prompt_tokens": 1, "completion_tokens": 1}}))
        monkeypatch.setattr(forwarder, "_get_client", lambda: client)
        resp = app_client.post("/v1/chat/completions", json={"model": "gpt-4o"})
        assert resp.status_code == 200


class TestStreamingThroughApp:

    def test_sse_semantics_preserved(self, app_client, monkeypatch):
        frames = [
            chunk_frame({"model": "gpt-4o", "choices": [{"delta": {"content": "a"}}]}),
            chunk_frame({"model": "gpt-4o", "choices": [{"delta": {"content": "b"}}]}),
            DONE,
        ]

        async def upstream():
            for f in frames:
                yield f

        client = mock_client(lambda req: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=upstream()))
        monkeypatch.setattr(forwarder, "_get_client", lambda: client)

        with app_client.stream(
            "POST", "/v1/chat/completions", json={"model": "gpt-4o", "stream": True}
        ) as resp:
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/event-stream")
            assert resp.headers["cache-control"] == "no-cache"
            body = b"".join(resp.iter_bytes())

        assert body == b"".join(frames)


# ============================================================
# 4. 价格表
# ============================================================

class TestPricing:

    def test_unknown_model_warns_and_counts(self, monkeypatch, caplog):
        config.reset_unpriced_stats()
        with caplog.at_level("WARNING"):
            micros = config.calculate_cost_micros("totally-unknown-model", 1000, 1000)
        assert micros == 0
        assert config.get_unpriced_stats()["by_model"]["totally-unknown-model"] == 1
        assert any("totally-unknown-model" in r.message for r in caplog.records)
        config.reset_unpriced_stats()

    def test_regex_rule(self):
        price = config.resolve_price("gpt-4o-2024-08-06")
        assert price == (2.50, 10.00)

    def test_prefix_rule_prefers_longest(self):
        assert config.resolve_price("gpt-4o-mini-2024-07-18") == (0.15, 0.60)

    def test_no_default_entry(self):
        assert "default" not in config.PRICING


# ============================================================
# 5. 整数金额与迁移
# ============================================================

class TestMigration:

    @pytest.mark.asyncio
    async def test_existing_db_is_migrated_and_backfilled(self, temp_db):
        # 造一个旧结构的库
        conn = sqlite3.connect(temp_db)
        conn.execute("""
            CREATE TABLE calls (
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
            )
        """)
        conn.execute(
            "INSERT INTO calls (request_id, project, model, endpoint, cost_usd) VALUES ('r','p','gpt-4o','/v1',0.0075)"
        )
        conn.execute("CREATE TABLE budgets (project TEXT PRIMARY KEY, daily_limit REAL, monthly_limit REAL)")
        conn.execute("INSERT INTO budgets VALUES ('p', 5.0, 50.0)")
        conn.commit()
        conn.close()

        await dbmod.init_db()

        rows = await dbmod.get_recent_calls(limit=5)
        assert rows[0]["cost_micros"] == 7500
        assert "usage_source" in rows[0]

        budget = await dbmod.get_budget("p")
        assert budget["daily_limit_micros"] == 5_000_000
        assert budget["monthly_limit_micros"] == 50_000_000

    @pytest.mark.asyncio
    async def test_cost_stored_as_integer(self, temp_db):
        await dbmod.init_db()
        await dbmod.log_call(
            model="gpt-4o", endpoint="/v1", input_tokens=1, output_tokens=1,
            cost_micros=123, latency_ms=1, status_code=200, project="p", request_id="r",
        )
        conn = sqlite3.connect(temp_db)
        value = conn.execute("SELECT cost_micros FROM calls WHERE request_id='r'").fetchone()[0]
        conn.close()
        assert value == 123
        assert isinstance(value, int)


# ============================================================
# 6. 告警去重
# ============================================================

class TestAlerter:

    @pytest.mark.asyncio
    async def test_webhook_cooldown(self, temp_db, monkeypatch):
        await dbmod.init_db()
        await dbmod.setup_budget("p", daily=0.001, monthly=100.0)
        await dbmod.log_call(
            model="gpt-4o", endpoint="/v1", input_tokens=1, output_tokens=1,
            cost_micros=999_000_000, latency_ms=1, status_code=200, project="p", request_id="r",
        )

        posts = []

        def handler(req):
            posts.append(json.loads(req.content))
            return httpx.Response(200, json={"ok": True})

        client = mock_client(handler)
        monkeypatch.setattr(alerter, "_get_client", lambda: client)
        monkeypatch.setattr(config, "WEBHOOK_URL", "https://hooks.example/1")
        monkeypatch.setattr(config, "ALERT_COOLDOWN", 3600)
        alerter.reset_cooldown()

        await alerter.check_and_alert("p")
        await alerter.check_and_alert("p")
        await alerter.check_and_alert("p")

        assert len(posts) == 1  # 冷却窗口内不重复发送

        alerter.reset_cooldown()
        await alerter.check_and_alert("p")
        assert len(posts) == 2
        await client.aclose()


# ============================================================
# 上游凭证透传
# ============================================================

def test_client_key_is_forwarded_when_no_global_upstream_key(monkeypatch):
    """没配全局上游 Key 时必须透传客户端凭证，否则「自带 Key」模式全部请求会被上游拒绝。"""
    monkeypatch.setattr(config, "UPSTREAM_API_KEY", "")
    headers = forwarder._prepare_request_headers({
        "Authorization": "Bearer sk-client",
        "X-Sentinel-Project": "evil",
        "Content-Type": "application/json",
    })
    assert headers["authorization"] == "Bearer sk-client"
    assert not any(k.lower().startswith("x-sentinel-") for k in headers)


def test_global_upstream_key_overrides_client_key(monkeypatch):
    monkeypatch.setattr(config, "UPSTREAM_API_KEY", "sk-global")
    headers = forwarder._prepare_request_headers({"Authorization": "Bearer sk-client"})
    assert headers["authorization"] == "Bearer sk-global"


def test_no_authorization_header_when_client_sends_none(monkeypatch):
    monkeypatch.setattr(config, "UPSTREAM_API_KEY", "")
    headers = forwarder._prepare_request_headers({"Content-Type": "application/json"})
    assert "authorization" not in {k.lower() for k in headers}
