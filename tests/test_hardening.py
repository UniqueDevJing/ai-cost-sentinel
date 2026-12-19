"""P0 加固回归测试：空价格表回退、启动校验、白名单精确匹配、参数校验、拒绝/失败记账。"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "sentinel-proxy"))

import config  # noqa: E402
import tracker.db as dbmod  # noqa: E402
import proxy.forwarder as forwarder  # noqa: E402

PROXY_DIR = Path(__file__).resolve().parent.parent / "sentinel-proxy"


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
def app_client(temp_db, monkeypatch):
    from fastapi.testclient import TestClient
    import main

    monkeypatch.setattr(config, "ADMIN_TOKEN", "admin-t")
    monkeypatch.setattr(config, "BUDGET_MODE", "notify_only")
    monkeypatch.setattr(config, "PROJECTS_MAP", {})
    monkeypatch.setattr(config, "WEBHOOK_URL", "")
    with TestClient(main.app) as client:
        yield client


class TestPricingStartup:
    def test_empty_path_falls_back_to_default(self):
        table = config.load_pricing("")
        assert config.pricing_entry_count(table) > 0
        assert table["exact"]["gpt-4o"] == (2.50, 10.00)

    def test_empty_env_still_loads_default_pricing(self):
        env = {**os.environ, "SENTINEL_PRICING_FILE": ""}
        code = (
            "import config; "
            "print(config.pricing_entry_count()); "
            "print(config.resolve_price('gpt-4o'))"
        )
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=str(PROXY_DIR), env=env,
            capture_output=True, text=True, check=True,
        )
        lines = result.stdout.strip().splitlines()
        assert int(lines[0]) > 0
        assert lines[1] == "(2.5, 10.0)"

    def test_lifespan_refuses_empty_pricing(self, temp_db, monkeypatch):
        from fastapi.testclient import TestClient
        import main

        monkeypatch.setattr(config, "pricing_entry_count", lambda *a, **k: 0)
        with pytest.raises(RuntimeError, match="价格表为空"):
            with TestClient(main.app):
                pass


class TestPathWhitelist:
    @pytest.mark.parametrize("path", [
        "chat/completions", "completions", "embeddings", "models",
        "images/generations", "moderations", "models/gpt-4o",
    ])
    def test_allowed(self, path):
        assert forwarder.is_allowed_path(path) is True

    @pytest.mark.parametrize("path", [
        "", "modelsXYZ", "chat-evil", "../models", "models/../admin",
        "models//x", "models\\x", "models x", "unknown/path",
    ])
    def test_rejected(self, path):
        assert forwarder.is_allowed_path(path) is False


class TestFailureLogging:
    def test_forwarder_connect_error_is_logged(self, temp_db, monkeypatch):
        async def run():
            await dbmod.init_db()

            async def boom(req):
                raise httpx.ConnectError("connection refused")

            client = httpx.AsyncClient(transport=httpx.MockTransport(boom))
            monkeypatch.setattr(forwarder, "_get_client", lambda: client)
            try:
                result = await forwarder.forward_request(
                    "POST", "/chat/completions", {},
                    json.dumps({"model": "gpt-4o"}).encode(),
                    project="team-a",
                )
            finally:
                await client.aclose()
            calls = await dbmod.get_recent_calls(limit=5)
            return result, calls

        result, calls = asyncio.run(run())
        assert result["status_code"] == 502
        assert len(calls) == 1
        row = calls[0]
        assert row["status_code"] == 502
        assert row["project"] == "team-a"
        assert row["model"] == "gpt-4o"
        assert "connection refused" in row["error_msg"]


class TestAdminValidation:
    def test_budget_requires_finite_positive(self, app_client):
        headers = {"Authorization": "Bearer admin-t"}
        for value in ("-1", "0", "nan", "inf", "1e309"):
            resp = app_client.post(
                "/sentinel/budget",
                params={"project": "p", "daily": value, "monthly": "10"},
                headers=headers,
            )
            assert resp.status_code == 422, (value, resp.text)
        ok = app_client.post(
            "/sentinel/budget",
            params={"project": "p", "daily": "1.5", "monthly": "20"},
            headers=headers,
        )
        assert ok.status_code == 200

    def test_calls_limit_and_days_bounds(self, app_client):
        headers = {"Authorization": "Bearer admin-t"}
        assert app_client.get("/sentinel/calls?limit=-1", headers=headers).status_code == 422
        assert app_client.get("/sentinel/calls?limit=0", headers=headers).status_code == 422
        assert app_client.get("/sentinel/calls?limit=1001", headers=headers).status_code == 422
        assert app_client.get("/sentinel/calls?limit=10", headers=headers).status_code == 200
        assert app_client.get("/sentinel/stats?days=0", headers=headers).status_code == 422
        assert app_client.get("/sentinel/stats?days=3651", headers=headers).status_code == 422
        assert app_client.get("/sentinel/stats?project=bad!", headers=headers).status_code == 422
        assert app_client.get("/sentinel/export/csv?project=bad!", headers=headers).status_code == 422

    def test_whitelist_bypass_returns_404_and_is_logged(self, app_client):
        resp = app_client.get("/v1/modelsXYZ")
        assert resp.status_code == 404
        calls = app_client.get(
            "/sentinel/calls?limit=5", headers={"Authorization": "Bearer admin-t"}
        ).json()["calls"]
        assert calls[0]["status_code"] == 404
        assert "路径不被支持" in calls[0]["error_msg"]

    def test_over_budget_422_is_logged(self, app_client, temp_db, monkeypatch):
        monkeypatch.setattr(config, "BUDGET_MODE", "reject")
        conn = sqlite3.connect(temp_db)
        conn.execute(
            "INSERT INTO budgets (project, daily_limit, monthly_limit,"
            " daily_limit_micros, monthly_limit_micros) VALUES ('default', 0.000001, 1, 1, 1000000)"
        )
        conn.execute(
            "INSERT INTO calls (request_id, project, model, endpoint, cost_micros, status_code)"
            " VALUES ('seed', 'default', 'gpt-4o', '/chat/completions', 12500000, 200)"
        )
        conn.commit()
        conn.close()

        resp = app_client.post("/v1/chat/completions", json={"model": "gpt-4o"})
        assert resp.status_code == 422
        calls = app_client.get(
            "/sentinel/calls?limit=5", headers={"Authorization": "Bearer admin-t"}
        ).json()["calls"]
        assert calls[0]["status_code"] == 422
        assert calls[0]["project"] == "default"
        assert "预算超限" in calls[0]["error_msg"]
