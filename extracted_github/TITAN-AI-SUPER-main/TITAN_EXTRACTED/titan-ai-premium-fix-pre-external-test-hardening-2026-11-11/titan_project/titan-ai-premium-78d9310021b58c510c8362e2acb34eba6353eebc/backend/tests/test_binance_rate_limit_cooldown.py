from __future__ import annotations

import email.message
import io
import json
import time
import urllib.error
import urllib.parse

import app.integrations.binance_adapter as adapter_module
from app.integrations.binance_adapter import BinanceConfig, BinanceTestnetAdapter


def test_binance_429_honors_retry_after_and_suppresses_followup_requests(monkeypatch):
    with adapter_module._RATE_LIMIT_LOCK:
        adapter_module._RATE_LIMIT_UNTIL = 0.0

    headers = email.message.Message()
    headers["Retry-After"] = "45"
    error = urllib.error.HTTPError(
        "https://testnet.binance.vision/api/v3/time",
        429,
        "Too Many Requests",
        headers,
        io.BytesIO(b'{"code":-1003,"msg":"Too many requests"}'),
    )
    calls = {"count": 0}

    def fail_with_429(*args, **kwargs):
        calls["count"] += 1
        raise error

    monkeypatch.setattr(adapter_module.urllib.request, "urlopen", fail_with_429)
    adapter = BinanceTestnetAdapter(BinanceConfig(enabled=True, environment="testnet", market="spot"))
    try:
        first = adapter._request("GET", "/api/v3/time")
        assert first["error"] == "binance_rate_limit_exceeded"
        assert first["status"] == 429
        assert first["retry_after_seconds"] >= 44

        second = adapter._request("GET", "/api/v3/time")
        assert second["error"] == "rate_limit_cooldown"
        assert second["retry_after_seconds"] > 0
        assert calls["count"] == 1
    finally:
        with adapter_module._RATE_LIMIT_LOCK:
            adapter_module._RATE_LIMIT_UNTIL = 0.0


def test_binance_418_uses_conservative_cooldown_when_retry_after_missing(monkeypatch):
    with adapter_module._RATE_LIMIT_LOCK:
        adapter_module._RATE_LIMIT_UNTIL = 0.0

    headers = email.message.Message()
    error = urllib.error.HTTPError(
        "https://testnet.binance.vision/api/v3/time",
        418,
        "IP Banned",
        headers,
        io.BytesIO(b'{"code":-1003,"msg":"IP banned"}'),
    )
    monkeypatch.setattr(adapter_module.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(error))
    adapter = BinanceTestnetAdapter(BinanceConfig(enabled=True, environment="testnet", market="spot"))
    try:
        result = adapter._request("GET", "/api/v3/time")
        assert result["error"] == "binance_rate_limit_exceeded"
        assert result["status"] == 418
        assert result["retry_after_seconds"] >= 59
    finally:
        with adapter_module._RATE_LIMIT_LOCK:
            adapter_module._RATE_LIMIT_UNTIL = 0.0


class _JsonResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps(self.payload).encode()


def _reset_binance_request_caches():
    with adapter_module._RATE_LIMIT_LOCK:
        adapter_module._RATE_LIMIT_UNTIL = 0.0
    with adapter_module._SERVER_TIME_OFFSET_LOCK:
        adapter_module._SERVER_TIME_OFFSET_CACHE.clear()


def test_signed_binance_requests_use_and_cache_exchange_server_time(monkeypatch):
    _reset_binance_request_caches()
    calls = {"time": 0, "signed": 0}
    local_reference_ms = int(time.time() * 1000)

    def fake_urlopen(request, timeout):
        url = request.full_url
        if url.endswith("/api/v3/time"):
            calls["time"] += 1
            return _JsonResponse({"serverTime": local_reference_ms + 4000})
        calls["signed"] += 1
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        assert int(query["timestamp"][0]) >= local_reference_ms + 3000
        assert query["recvWindow"] == ["10000"]
        assert "signature" in query
        return _JsonResponse({"ok": True})

    monkeypatch.setattr(adapter_module.urllib.request, "urlopen", fake_urlopen)
    adapter = BinanceTestnetAdapter(BinanceConfig(enabled=True, environment="testnet", market="spot"))
    monkeypatch.setattr(adapter, "_api_key", lambda: "test-api-key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "test-api-secret")

    first = adapter._request("GET", "/api/v3/account", signed=True)
    second = adapter._request("GET", "/api/v3/account", signed=True)

    assert first == {"ok": True}
    assert second == {"ok": True}
    assert calls == {"time": 1, "signed": 2}
    _reset_binance_request_caches()


def test_futures_signed_requests_use_futures_server_time_endpoint(monkeypatch):
    _reset_binance_request_caches()
    calls = []

    def fake_urlopen(request, timeout):
        url = request.full_url
        calls.append(url)
        if url.endswith("/fapi/v1/time"):
            return _JsonResponse({"serverTime": int(time.time() * 1000) + 1500})
        assert "/fapi/v2/account?" in url
        return _JsonResponse({"canTrade": True, "positions": []})

    monkeypatch.setattr(adapter_module.urllib.request, "urlopen", fake_urlopen)
    adapter = BinanceTestnetAdapter(BinanceConfig(enabled=True, environment="testnet", market="futures"))
    monkeypatch.setattr(adapter, "_api_key", lambda: "test-futures-key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "test-futures-secret")

    result = adapter._request("GET", "/fapi/v2/account", signed=True)

    assert result["canTrade"] is True
    assert len(calls) == 2
    assert calls[0] == adapter_module.FUTURES_TESTNET_BASE + "/fapi/v1/time"
    _reset_binance_request_caches()


def test_timestamp_error_resynchronizes_and_retries_signed_request_once(monkeypatch):
    _reset_binance_request_caches()
    calls = {"time": 0, "signed": 0}
    local_reference_ms = int(time.time() * 1000)

    def fake_urlopen(request, timeout):
        url = request.full_url
        if url.endswith("/api/v3/time"):
            calls["time"] += 1
            offset = 0 if calls["time"] == 1 else 5000
            return _JsonResponse({"serverTime": local_reference_ms + offset})
        calls["signed"] += 1
        if calls["signed"] == 1:
            headers = email.message.Message()
            raise urllib.error.HTTPError(
                url, 400, "Bad Request", headers,
                io.BytesIO(b'{"code":-1021,"msg":"Timestamp outside recvWindow"}'),
            )
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        assert int(query["timestamp"][0]) >= local_reference_ms + 4000
        return _JsonResponse({"ok": True, "retried": True})

    monkeypatch.setattr(adapter_module.urllib.request, "urlopen", fake_urlopen)
    adapter = BinanceTestnetAdapter(BinanceConfig(enabled=True, environment="testnet", market="spot"))
    monkeypatch.setattr(adapter, "_api_key", lambda: "test-api-key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "test-api-secret")

    result = adapter._request("GET", "/api/v3/account", signed=True)

    assert result == {"ok": True, "retried": True}
    assert calls == {"time": 2, "signed": 2}
    _reset_binance_request_caches()


def test_signed_request_fails_closed_when_server_time_cannot_be_read(monkeypatch):
    _reset_binance_request_caches()
    calls = []

    def fail_time_sync(request, timeout):
        calls.append(request.full_url)
        raise urllib.error.URLError("network unavailable")

    monkeypatch.setattr(adapter_module.urllib.request, "urlopen", fail_time_sync)
    adapter = BinanceTestnetAdapter(BinanceConfig(enabled=True, environment="testnet", market="spot"))
    monkeypatch.setattr(adapter, "_api_key", lambda: "test-api-key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "test-api-secret")

    result = adapter._request("GET", "/api/v3/account", signed=True)

    assert result["error"] == "binance_server_time_sync_failed"
    assert calls == [adapter_module.SPOT_TESTNET_BASE + "/api/v3/time"]
    _reset_binance_request_caches()
