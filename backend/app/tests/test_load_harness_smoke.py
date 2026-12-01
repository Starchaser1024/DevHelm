from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import httpx

PROJECT_ROOT = Path(__file__).resolve().parents[3]
HARNESS_PATH = PROJECT_ROOT / "scripts" / "load_test_webhook.py"


def _load_harness_module():
    spec = importlib.util.spec_from_file_location("load_test_webhook", HARNESS_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_local_mock_llm_server_supports_429_injection_and_structured_json() -> None:
    harness = _load_harness_module()
    port = harness._free_port()
    server = harness.LocalMockLLMServer(port)
    server.configure(delay_ms=5, fail_429_count=2, retry_after_seconds=0.05)
    server.start()
    try:
        r1 = httpx.post(f"{server.base_url}/chat/completions", json={"messages": []}, timeout=5.0)
        r2 = httpx.post(f"{server.base_url}/chat/completions", json={"messages": []}, timeout=5.0)
        r3 = httpx.post(f"{server.base_url}/chat/completions", json={"messages": []}, timeout=5.0)
        assert r1.status_code == 429
        assert r2.status_code == 429
        assert r3.status_code == 200
        body = r3.json()
        assert body["choices"][0]["message"]["content"]
        snap = server.snapshot()
        assert snap["total_requests"] == 3
        assert snap["rate_limited_requests"] == 2
        assert snap["succeeded_requests"] == 1
    finally:
        server.stop()
