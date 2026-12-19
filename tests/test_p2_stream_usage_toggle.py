"""P2 测试：SENTINEL_INJECT_STREAM_USAGE 开关（兼容拒绝 stream_options 的老网关）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

PROXY_DIR = Path(__file__).resolve().parent.parent / "sentinel-proxy"
if str(PROXY_DIR) not in sys.path:
    sys.path.insert(0, str(PROXY_DIR))

import config  # noqa: E402
import main  # noqa: E402
from proxy import forwarder  # noqa: E402
from tracker import db as tracker_db  # noqa: E402


@pytest_asyncio.fixture
async def temp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(tracker_db, "DB_PATH", tmp_path / "test.db")
    tracker_db._pool = None
    await tracker_db.init_db()
    yield
    if tracker_db._pool is not None:
        await tracker_db._pool.close()
        tracker_db._pool = None


def mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def frame(obj: dict) -> bytes:
    return b"data: " + json.dumps(obj).encode() + b"\n\n"


async def drain(generator) -> bytes:
    out = b""
    async for chunk in generator:
        out += chunk
    return out


@pytest.mark.asyncio
async def test_inject_disabled_leaves_request_untouched_and_preserves_frames(temp_db, monkeypatch):
    monkeypatch.setattr(config, "INJECT_STREAM_USAGE", False)
    seen = {}

    def handler(req):
        seen["body"] = json.loads(req.content)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                frame({"model": "gpt-4o", "choices": [{"delta": {"content": "hi"}}]})
                + frame({"model": "gpt-4o", "choices": [],
                         "usage": {"prompt_tokens": 9, "completion_tokens": 3}})
                + b"data: [DONE]\n\n"
            ),
        )

    client = mock_client(handler)
    monkeypatch.setattr(forwarder, "_get_client", lambda: client)

    original = {
        "model": "gpt-4o",
        "stream": True,
        "stream_options": {"include_usage": False},
    }
    body = json.dumps(original).encode()
    result = await forwarder.forward_request("POST", "/chat/completions", {}, body)
    forwarded = await drain(result["stream"])
    await client.aclose()

    assert seen["body"] == original
    assert b'"usage"' in forwarded
    row = (await tracker_db.get_recent_calls(limit=1))[0]
    assert row["input_tokens"] == 9
    assert row["output_tokens"] == 3
    assert row["usage_source"] == "upstream"


@pytest.mark.asyncio
async def test_inject_disabled_without_upstream_usage_marks_estimated(temp_db, monkeypatch):
    monkeypatch.setattr(config, "INJECT_STREAM_USAGE", False)
    monkeypatch.setattr(forwarder, "_encoder_tried", True, raising=False)
    monkeypatch.setattr(forwarder, "_encoder", None, raising=False)
    seen = {}

    def handler(req):
        seen["body"] = json.loads(req.content)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                frame({"model": "gpt-4o", "choices": [{"delta": {"content": "hello world"}}]})
                + b"data: [DONE]\n\n"
            ),
        )

    client = mock_client(handler)
    monkeypatch.setattr(forwarder, "_get_client", lambda: client)

    body = json.dumps({
        "model": "gpt-4o", "stream": True,
        "messages": [{"role": "user", "content": "say hello"}],
    }).encode()
    result = await forwarder.forward_request("POST", "/chat/completions", {}, body)
    await drain(result["stream"])
    await client.aclose()

    assert "stream_options" not in seen["body"]
    row = (await tracker_db.get_recent_calls(limit=1))[0]
    assert row["usage_source"] == "estimated"
    assert row["input_tokens"] > 0
    assert row["output_tokens"] > 0


@pytest.mark.asyncio
async def test_health_exposes_inject_stream_usage():
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/sentinel/health")
    assert resp.status_code == 200
    assert resp.json()["inject_stream_usage"] == config.INJECT_STREAM_USAGE
