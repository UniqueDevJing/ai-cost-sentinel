"""P1 测试：CRLF SSE 帧解析与上游连接失败落账。"""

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


def crlf_frame(obj: dict) -> bytes:
    return b"data: " + json.dumps(obj).encode() + b"\r\n\r\n"


CRLF_DONE = b"data: [DONE]\r\n\r\n"


async def drain(generator) -> bytes:
    out = b""
    async for chunk in generator:
        out += chunk
    return out


@pytest.mark.asyncio
async def test_crlf_stream_usage_parsed_across_chunks(temp_db, monkeypatch):
    usage_frame = crlf_frame({
        "model": "gpt-4o",
        "choices": [],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7},
    })
    cut = len(usage_frame) // 2
    chunks = [
        crlf_frame({"model": "gpt-4o", "choices": [{"delta": {"content": "he"}}]}),
        usage_frame[:cut],
        usage_frame[cut:],
        CRLF_DONE,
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
    }).encode()
    result = await forwarder.forward_request("POST", "/chat/completions", {}, body)
    forwarded = await drain(result["stream"])
    await client.aclose()

    assert forwarded == b"".join(chunks)
    row = (await tracker_db.get_recent_calls(limit=1))[0]
    assert row["input_tokens"] == 11
    assert row["output_tokens"] == 7
    assert row["usage_source"] == "upstream"


@pytest.mark.asyncio
async def test_crlf_usage_only_frame_stripped(temp_db, monkeypatch):
    content_frame = crlf_frame({"model": "gpt-4o", "choices": [{"delta": {"content": "hi"}}]})
    usage_frame = crlf_frame({
        "model": "gpt-4o", "choices": [],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2},
    })

    async def upstream():
        for c in (content_frame, usage_frame, CRLF_DONE):
            yield c

    client = mock_client(lambda req: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=upstream()))
    monkeypatch.setattr(forwarder, "_get_client", lambda: client)

    body = json.dumps({"model": "gpt-4o", "stream": True}).encode()
    result = await forwarder.forward_request("POST", "/chat/completions", {}, body)
    forwarded = await drain(result["stream"])
    await client.aclose()

    assert forwarded == content_frame + CRLF_DONE
    assert b'"usage"' not in forwarded
    row = (await tracker_db.get_recent_calls(limit=1))[0]
    assert row["input_tokens"] == 5
    assert row["output_tokens"] == 2
    assert row["usage_source"] == "upstream"


@pytest.mark.asyncio
async def test_nonstream_connect_error_is_logged(temp_db, monkeypatch):
    def handler(req):
        raise httpx.ConnectError("connection refused to https://internal-upstream.example/v1")

    client = mock_client(handler)
    monkeypatch.setattr(forwarder, "_get_client", lambda: client)

    result = await forwarder.forward_request(
        "POST", "/chat/completions",
        {
            "x-sentinel-feature": "chat",
            "x-sentinel-session": "sess-1",
            "x-sentinel-user": "u-1",
        },
        json.dumps({"model": "gpt-4o"}).encode(),
        project="team-a",
    )
    await client.aclose()

    assert result["status_code"] == 502
    row = (await tracker_db.get_recent_calls(limit=1, project="team-a"))[0]
    assert row["request_id"] == result["request_id"]
    assert row["status_code"] == 502
    assert row["model"] == "gpt-4o"
    assert row["endpoint"] == "/chat/completions"
    assert row["input_tokens"] == 0
    assert row["output_tokens"] == 0
    assert row["cost_micros"] == 0
    assert row["feature"] == "chat"
    assert row["session_id"] == "sess-1"
    assert row["user_id"] == "u-1"
    assert "internal-upstream.example" in row["error_msg"]


@pytest.mark.asyncio
async def test_stream_handshake_failure_logged_and_reservation_released(temp_db, monkeypatch):
    await tracker_db.setup_budget("team-a", daily=5.0, monthly=50.0)
    reservation = await tracker_db.reserve_budget("team-a", 1000)
    assert reservation["ok"]

    def handler(req):
        raise httpx.ConnectError("upstream connection reset")

    client = mock_client(handler)
    monkeypatch.setattr(forwarder, "_get_client", lambda: client)

    body = json.dumps({"model": "gpt-4o", "stream": True}).encode()
    result = await forwarder.forward_request(
        "POST", "/chat/completions", {}, body,
        project="team-a", reservation_id=reservation["reservation_id"],
    )
    await client.aclose()

    assert result["status_code"] == 502
    row = (await tracker_db.get_recent_calls(limit=1, project="team-a"))[0]
    assert row["request_id"] == result["request_id"]
    assert row["status_code"] == 502
    assert row["cost_micros"] == 0
    assert await tracker_db.get_active_reserved_micros("team-a") == 0
