"""Pricing file configuration hardening tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

PROXY_DIR = Path(__file__).resolve().parent.parent / "sentinel-proxy"
if str(PROXY_DIR) not in sys.path:
    sys.path.insert(0, str(PROXY_DIR))

import config
import main


def test_empty_env_pricing_file_falls_back_to_default(tmp_path):
    """compose/.env 里写 SENTINEL_PRICING_FILE= 空串不能把价格表变成 0 条。"""
    env = os.environ.copy()
    env["SENTINEL_PRICING_FILE"] = ""
    env["PYTHONPATH"] = str(PROXY_DIR)
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, config; print(json.dumps({"
            "'file': config.PRICING_FILE, 'rules': config.pricing_entry_count(), "
            "'gpt4o': config.resolve_price('gpt-4o')}))",
        ],
        cwd=str(PROXY_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert Path(data["file"]).name == "pricing.json"
    assert data["rules"] > 0
    assert data["gpt4o"] is not None


def test_load_pricing_blank_path_uses_configured_file():
    table = config.load_pricing("")
    assert config.pricing_entry_count(table) > 0
    assert config.resolve_price("gpt-4o") is not None


@pytest.mark.asyncio
async def test_lifespan_refuses_start_with_empty_pricing(monkeypatch):
    empty = {"exact": {}, "prefixes": [], "patterns": [], "version": "none"}
    monkeypatch.setattr(config, "_PRICING", empty)
    with pytest.raises(RuntimeError, match="价格表为空"):
        async with main.lifespan(main.app):
            pass


@pytest.mark.asyncio
async def test_health_reports_pricing_rule_count():
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/sentinel/health")
    body = resp.json()
    assert resp.status_code == 200
    assert body["status"] == "ok"
    assert body["pricing_rules"] == config.pricing_entry_count()
    assert body["pricing_rules"] > 0
