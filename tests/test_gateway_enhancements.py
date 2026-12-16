"""测试网关增强功能：缓存折扣计费、LiteLLM 定价转换、死循环熔断与归因字段。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

PROXY_DIR = Path(__file__).resolve().parent.parent / "sentinel-proxy"
if str(PROXY_DIR) not in sys.path:
    sys.path.insert(0, str(PROXY_DIR))

import config  # noqa: E402
import main  # noqa: E402
from alerter.loop_guard import loop_guard  # noqa: E402
from proxy import forwarder  # noqa: E402
from scripts.sync_litellm_pricing import convert_litellm_catalog  # noqa: E402
from tracker import db as tracker_db  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_loop_guard():
    loop_guard.reset()
    yield
    loop_guard.reset()


def test_cached_tokens_discount_micros(tmp_path):
    pricing_file = tmp_path / "pricing.json"
    pricing_file.write_text(
        json.dumps(
            {
                "models": {
                    "deepseek-chat": {
                        "input": 0.27,
                        "output": 1.10,
                        "cached_input": 0.07,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    config.reload_pricing(str(pricing_file))
    try:
        # 1_000_000 input (800_000 cached + 200_000 uncached) + 100_000 output
        # = 0.2 * 0.27 + 0.8 * 0.07 + 0.1 * 1.10 = 0.054 + 0.056 + 0.110 = 0.220 USD
        micros = config.calculate_cost_micros(
            "deepseek-chat", input_t=1_000_000, output_t=100_000, cached_t=800_000
        )
        assert micros == 220_000
    finally:
        config.reload_pricing()


def test_litellm_catalog_conversion():
    sample = {
        "sample_spec": {"input_cost_per_token": 0.1},
        "gpt-4o": {
            "input_cost_per_token": 2.5e-6,
            "output_cost_per_token": 1.0e-5,
            "cache_read_input_token_cost": 1.25e-6,
        },
        "unrelated-model": {
            "input_cost_per_token": 1.0e-6,
            "output_cost_per_token": 2.0e-6,
        },
    }
    converted = convert_litellm_catalog(sample)
    assert "gpt-4o" in converted
    assert converted["gpt-4o"] == {"input": 2.5, "output": 10.0, "cached_input": 1.25}
    assert "unrelated-model" not in converted
    assert "sample_spec" not in converted


@pytest.mark.asyncio
async def test_loop_guard_blocks_repeated_requests_with_429(monkeypatch):
    monkeypatch.setattr(config, "LOOP_GUARD_LIMIT", 3)
    monkeypatch.setattr(config, "LOOP_GUARD_WINDOW", 60.0)
    monkeypatch.setattr(config, "BUDGET_MODE", "notify_only")
    monkeypatch.setattr(config, "PROJECTS_MAP", {})

    fake_result = {
        "status_code": 200,
        "headers": {"content-type": "application/json"},
        "body": b'{"id":"ok"}',
        "is_stream": False,
        "cost_micros": 0,
        "cost_usd": 0.0,
        "request_id": "req1",
        "latency_ms": 5,
    }
    with patch("main.forward_request", new=AsyncMock(return_value=fake_result)):
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            headers = {"x-sentinel-session": "sess-loop-1"}
            payload = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]}
            for _ in range(3):
                r = await client.post("/v1/chat/completions", json=payload, headers=headers)
                assert r.status_code == 200
            blocked = await client.post("/v1/chat/completions", json=payload, headers=headers)
            assert blocked.status_code == 429
            assert blocked.json()["reason"] == "loop_detected"


@pytest.mark.asyncio
async def test_feature_session_and_cached_tokens_logged(tmp_path, monkeypatch):
    db_file = tmp_path / "test_calls.db"
    monkeypatch.setattr(tracker_db, "DB_PATH", db_file)
    tracker_db._pool = None
    await tracker_db.init_db()

    upstream_json = json.dumps(
        {
            "model": "gpt-4o-mini",
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "prompt_tokens_details": {"cached_tokens": 60},
            },
        }
    ).encode()
    fake_resp = httpx.Response(200, content=upstream_json, headers={"content-type": "application/json"})

    mock_client = AsyncMock()
    mock_client.request = AsyncMock(return_value=fake_resp)
    monkeypatch.setattr(forwarder, "_get_client", lambda: mock_client)

    try:
        res = await forwarder.forward_request(
            method="POST",
            path="/chat/completions",
            headers={
                "x-sentinel-feature": "triage-agent",
                "x-sentinel-session": "sess-99",
            },
            body=b'{"model":"gpt-4o-mini","messages":[]}',
            project="default",
        )
        assert res["status_code"] == 200
        rows = await tracker_db.get_recent_calls(limit=5, project="default")
        assert len(rows) == 1
        assert rows[0]["cached_tokens"] == 60
        assert rows[0]["feature"] == "triage-agent"
        assert rows[0]["session_id"] == "sess-99"
        assert rows[0]["ttft_ms"] >= 0
    finally:
        if tracker_db._pool is not None:
            await tracker_db._pool.close()
            tracker_db._pool = None
