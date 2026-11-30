from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from app import star_app


class RequestStub:
    pass


class FakeDB:
    def __init__(self):
        self.closed = False
        self.expired = False

    def close(self):
        self.closed = True

    def expire_all(self):
        self.expired = True


class ConnectedTestnetAdapter:
    def __init__(self, config):
        assert config.environment == "testnet"
        assert config.enabled is True
        self.market = config.market

    def status(self):
        return {"configured": True, "connected": True, "account_can_trade": True}

    def validate_testnet_trade_permission(self, symbol):
        assert symbol == "BTCUSDT"
        return {
            "ok": True, "verified": True, "order_submitted": False,
            "matching_engine_reached": False, "market": self.market,
        }


def _prepare(monkeypatch, market="futures", state=None):
    db = FakeDB()
    saved = []
    state_calls = []
    start_bot_calls = []
    worker_start_calls = []
    worker_stop_calls = []
    worker = SimpleNamespace(
        start=lambda **kwargs: worker_start_calls.append(kwargs) or {
            "ok": True, "running": True, "account_target": "testnet", "market": market,
        },
        stop=lambda **kwargs: worker_stop_calls.append(kwargs) or {"ok": True},
        status=lambda: {"running": False},
    )
    monkeypatch.setattr(star_app, "_binance_auth_error", lambda request: None)
    monkeypatch.setattr(star_app, "body", lambda request: asyncio.sleep(0, result={
        "api_key": "testnet-key", "api_secret": "testnet-secret", "market": market,
    }))
    monkeypatch.setattr(star_app, "BinanceTestnetAdapter", ConnectedTestnetAdapter)
    monkeypatch.setattr(star_app, "save_testnet_credentials",
                        lambda key, secret, selected_market: saved.append((key, secret, selected_market)))
    monkeypatch.setattr(star_app, "db_sess", lambda: db)
    monkeypatch.setattr(star_app.core_service, "get_state", lambda session: state or {
        "bot_run_state": "stopped", "account_target": "demo", "emergency_stop": False,
    })
    monkeypatch.setattr(star_app.core_service, "set_state",
                        lambda session, **kwargs: state_calls.append(kwargs) or {})
    monkeypatch.setattr(star_app.core_service, "start_bot",
                        lambda session, **kwargs: start_bot_calls.append(kwargs) or {
                            "ok": True, "checks": {"account_target": "testnet"},
                        })
    monkeypatch.setattr(star_app.core_service, "reset_emergency_stop",
                        lambda session: {"ok": True})
    from app.services.demo_worker_supervisor import demo_worker_supervisor
    monkeypatch.setattr(demo_worker_supervisor, "start", worker.start)
    monkeypatch.setattr(demo_worker_supervisor, "stop", worker.stop)
    monkeypatch.setattr(demo_worker_supervisor, "status", worker.status)
    return db, saved, state_calls, start_bot_calls, worker_start_calls, worker_stop_calls


@pytest.mark.parametrize("market", ["spot", "futures"])
def test_verified_testnet_credentials_auto_start_supervised_worker(monkeypatch, market):
    db, saved, state_calls, start_bot_calls, worker_start_calls, worker_stop_calls = _prepare(
        monkeypatch, market,
    )

    response = asyncio.run(star_app.binance_testnet_save(RequestStub()))
    payload = json.loads(response.body.decode("utf-8"))

    assert response.status_code == 200
    assert payload["ok"] is True
    assert payload["saved"] is True
    assert payload["auto_started"] is True
    assert payload["trade_permission"]["verified"] is True
    assert payload["trade_permission"]["order_submitted"] is False
    assert saved == [("testnet-key", "testnet-secret", market)]
    assert state_calls == [{"account_target": "testnet", "market_type": market}]
    assert start_bot_calls == [{"account_target": "testnet"}]
    assert worker_start_calls == [{
        "market": market, "account_target": "testnet", "interval_seconds": 60,
    }]
    assert worker_stop_calls == []
    assert db.closed and db.expired
    assert "testnet-secret" not in response.body.decode("utf-8")


def test_trade_permission_failure_does_not_save_or_start(monkeypatch):
    db = FakeDB()
    saved = []
    started = []

    class ReadOnlyAdapter(ConnectedTestnetAdapter):
        def validate_testnet_trade_permission(self, symbol):
            return {"ok": False, "verified": False, "order_submitted": False,
                    "error": "api_key_trade_permission_denied"}

    monkeypatch.setattr(star_app, "_binance_auth_error", lambda request: None)
    monkeypatch.setattr(star_app, "body", lambda request: asyncio.sleep(0, result={
        "api_key": "testnet-key", "api_secret": "testnet-secret", "market": "futures",
    }))
    monkeypatch.setattr(star_app, "BinanceTestnetAdapter", ReadOnlyAdapter)
    monkeypatch.setattr(star_app, "save_testnet_credentials", lambda *args: saved.append(args))
    monkeypatch.setattr(star_app, "db_sess", lambda: db)
    from app.services.demo_worker_supervisor import demo_worker_supervisor
    monkeypatch.setattr(demo_worker_supervisor, "start", lambda **kwargs: started.append(kwargs))

    response = asyncio.run(star_app.binance_testnet_save(RequestStub()))
    payload = json.loads(response.body.decode("utf-8"))

    assert response.status_code == 409
    assert payload["error"] == "testnet_trade_permission_not_verified"
    assert payload["saved"] is False
    assert saved == []
    assert started == []
    assert db.closed is False


def test_active_live_worker_is_never_stopped_or_modified_for_testnet_setup(monkeypatch):
    db, saved, state_calls, start_bot_calls, worker_start_calls, worker_stop_calls = _prepare(
        monkeypatch, "futures",
        state={"bot_run_state": "running", "account_target": "live", "emergency_stop": False},
    )

    response = asyncio.run(star_app.binance_testnet_save(RequestStub()))
    payload = json.loads(response.body.decode("utf-8"))

    assert response.status_code == 409
    assert payload["error"] == "live_worker_active_testnet_switch_refused"
    assert saved == []
    assert state_calls == []
    assert start_bot_calls == []
    assert worker_start_calls == []
    assert worker_stop_calls == []
    assert db.closed


def test_emergency_reset_failure_keeps_testnet_saved_but_worker_stopped(monkeypatch):
    db, saved, state_calls, start_bot_calls, worker_start_calls, _ = _prepare(
        monkeypatch, "futures",
        state={"bot_run_state": "stopped", "account_target": "testnet", "emergency_stop": True},
    )
    monkeypatch.setattr(
        star_app.core_service, "reset_emergency_stop",
        lambda session: (_ for _ in ()).throw(ValueError("reconciliation_required_before_emergency_reset")),
    )

    response = asyncio.run(star_app.binance_testnet_save(RequestStub()))
    payload = json.loads(response.body.decode("utf-8"))

    assert response.status_code == 409
    assert payload["saved"] is True
    assert payload["auto_started"] is False
    assert payload["error"] == "testnet_emergency_reset_checks_failed"
    assert saved == [("testnet-key", "testnet-secret", "futures")]
    assert start_bot_calls == []
    assert worker_start_calls == []
    assert db.closed


def test_previous_non_live_worker_must_stop_before_credentials_are_replaced(monkeypatch):
    db, saved, state_calls, start_bot_calls, worker_start_calls, worker_stop_calls = _prepare(
        monkeypatch, "spot",
        state={"bot_run_state": "running", "account_target": "testnet", "emergency_stop": False},
    )
    from app.services.demo_worker_supervisor import demo_worker_supervisor
    monkeypatch.setattr(demo_worker_supervisor, "stop", lambda **kwargs: {
        "ok": False, "error": "trading_worker_stop_timeout",
    })

    response = asyncio.run(star_app.binance_testnet_save(RequestStub()))
    payload = json.loads(response.body.decode("utf-8"))

    assert response.status_code == 503
    assert payload["saved"] is False
    assert payload["error"] == "previous_worker_did_not_stop"
    assert saved == []
    assert start_bot_calls == []
    assert worker_start_calls == []
    assert db.closed
