from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.services import binance_execution as execution_module
from app.services.binance_execution import binance_execution_service
from app.integrations.binance_adapter import (
    BinanceConfig,
    BinanceTestnetAdapter,
    BinanceLiveAdapter,
    SPOT_LIVE_BASE,
    FUTURES_LIVE_BASE,
    SPOT_TESTNET_BASE,
    FUTURES_TESTNET_BASE,
)


def test_binance_adapter_selects_isolated_environment_endpoints():
    assert BinanceTestnetAdapter(BinanceConfig(environment="testnet", market="spot"))._base_url() == SPOT_TESTNET_BASE
    assert FUTURES_TESTNET_BASE == "https://demo-fapi.binance.com"
    assert BinanceTestnetAdapter(BinanceConfig(environment="testnet", market="futures"))._base_url() == FUTURES_TESTNET_BASE
    assert BinanceTestnetAdapter(BinanceConfig(environment="live", market="spot"))._base_url() == SPOT_LIVE_BASE
    assert BinanceTestnetAdapter(BinanceConfig(environment="live", market="futures"))._base_url() == FUTURES_LIVE_BASE


def test_live_capability_is_available_but_does_not_auto_start(monkeypatch):
    from app.core.config import Settings

    monkeypatch.delenv("TITAN_LIVE_TRADING_ENABLED", raising=False)
    assert Settings().live_trading_enabled is True
    monkeypatch.setenv("TITAN_LIVE_TRADING_ENABLED", "true")
    assert Settings().live_trading_enabled is True


def test_live_execution_gate_accepts_explicit_approval_and_supervised_worker(monkeypatch):
    monkeypatch.setattr(settings, "live_trading_enabled", True)
    adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=True, environment="live", market="spot",
        live_confirmed_by_user=True, live_geo_eligible_confirmed=True,
        live_kyc_confirmed=True, live_rate_limit_control_enabled=True,
        live_worker_ready=True,
    ))
    monkeypatch.setattr(adapter, "_api_key", lambda: "masked-key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "masked-secret")
    assert adapter._execution_ready() is None


def test_live_adapter_direct_execution_is_not_disabled_by_legacy_server_flag(monkeypatch):
    monkeypatch.setattr(settings, "live_trading_enabled", False)
    adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=True, environment="live", market="spot",
        live_confirmed_by_user=True, live_worker_ready=True,
    ))
    monkeypatch.setattr(adapter, "_api_key", lambda: "masked-key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "masked-secret")
    assert adapter._execution_ready() is None


def test_live_status_performs_read_only_account_and_permission_checks(monkeypatch):
    adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=True, environment="live", market="spot",
        api_key_ref="env:BINANCE_LIVE_API_KEY",
        api_secret_ref="env:BINANCE_LIVE_API_SECRET",
    ))
    monkeypatch.setattr(adapter, "_api_key", lambda: "masked-key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "masked-secret")
    calls = []
    def fake_request(method, path, signed=False, params=None):
        calls.append((method, path, signed))
        if path == "/api/v3/account":
            return {"canTrade": True, "balances": []}
        if path == "/sapi/v1/account/apiRestrictions":
            return {"ipRestrict": True, "enableSpotAndMarginTrading": True,
                    "enableWithdrawals": False, "enableInternalTransfer": False}
        raise AssertionError("Unexpected Live request")
    monkeypatch.setattr(adapter, "_request", fake_request)
    status = adapter.status()
    assert status["configured"] is True
    assert status["connected"] is True
    assert status["permissions_verified"] is True
    assert status["execution_ready"] is False
    assert calls == [("GET", "/api/v3/account", True),
                     ("GET", "/sapi/v1/account/apiRestrictions", True)]


def test_futures_exchange_info_does_not_send_unsupported_symbol_parameter(monkeypatch):
    adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=False, environment="testnet", market="futures",
    ))
    calls = []
    expected = {"symbols": [{"symbol": "BTCUSDT", "status": "TRADING"}]}
    def fake_request(method, path, signed=False, params=None):
        calls.append((method, path, signed, dict(params or {})))
        return expected
    monkeypatch.setattr(adapter, "_request", fake_request)
    result = adapter.get_exchange_info("BTC/USDT")
    assert result == expected
    assert calls == [("GET", "/fapi/v1/exchangeInfo", False, {})]


def test_testnet_account_read_does_not_claim_api_key_trade_permission(monkeypatch):
    adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=True, environment="testnet", market="spot",
        api_key_ref="env:BINANCE_TESTNET_API_KEY",
        api_secret_ref="env:BINANCE_TESTNET_API_SECRET",
    ))
    monkeypatch.setattr(adapter, "_api_key", lambda: "masked-key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "masked-secret")
    calls = []
    def fake_request(method, path, signed=False, params=None):
        calls.append((method, path, signed))
        return {"canTrade": True, "balances": []}
    monkeypatch.setattr(adapter, "_request", fake_request)
    status = adapter.status()
    assert status["connected"] is True
    assert status["account_can_trade"] is True
    assert status["trade_permission"] is None
    assert status["api_key_trade_permission_verified"] is None
    assert status["execution_ready"] is False
    assert status["execution_readiness_check"] == "api_key_trade_permission_requires_test_order_validation"
    assert calls == [("GET", "/api/v3/account", True)]

def test_testnet_status_blocks_when_account_level_trading_is_disabled(monkeypatch):
    adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=True, environment="testnet", market="spot",
        api_key_ref="env:BINANCE_TESTNET_API_KEY",
        api_secret_ref="env:BINANCE_TESTNET_API_SECRET",
    ))
    monkeypatch.setattr(adapter, "_api_key", lambda: "masked-key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "masked-secret")
    monkeypatch.setattr(adapter, "_request", lambda *args, **kwargs: {"canTrade": False, "balances": []})
    status = adapter.status()
    assert status["connected"] is True
    assert status["account_can_trade"] is False
    assert status["execution_ready"] is False
    assert status["execution_readiness_check"] == "binance_account_trading_disabled"
    assert status["permission_check"] == "binance_account_trading_disabled"


def test_spot_status_rejects_malformed_account_payload(monkeypatch):
    adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=True, environment="testnet", market="spot",
        api_key_ref="env:BINANCE_TESTNET_API_KEY",
        api_secret_ref="env:BINANCE_TESTNET_API_SECRET",
    ))
    monkeypatch.setattr(adapter, "_api_key", lambda: "masked-key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "masked-secret")
    monkeypatch.setattr(adapter, "_request", lambda *args, **kwargs: {"unexpected": "payload"})
    status = adapter.status()
    assert status["configured"] is True
    assert status["connected"] is False
    assert status["account_check"] == "invalid_or_error_response"
    assert status["execution_ready"] is False


def test_futures_status_rejects_malformed_account_payload(monkeypatch):
    adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=True, environment="testnet", market="futures",
        api_key_ref="env:BINANCE_TESTNET_FUTURES_API_KEY",
        api_secret_ref="env:BINANCE_TESTNET_FUTURES_API_SECRET",
    ))
    monkeypatch.setattr(adapter, "_api_key", lambda: "masked-key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "masked-secret")
    monkeypatch.setattr(adapter, "_request", lambda *args, **kwargs: {"canTrade": True, "positions": []})
    status = adapter.status()
    assert status["configured"] is True
    assert status["connected"] is False
    assert status["account_check"] == "invalid_or_error_response"
    assert status["execution_ready"] is False

def test_invalid_binance_market_never_falls_back_to_spot():
    adapter = BinanceTestnetAdapter(BinanceConfig(environment="testnet", market="futuresx"))
    try:
        adapter._base_url()
        assert False, "Unsupported market must not select Spot endpoint"
    except RuntimeError as exc:
        assert "unsupported_binance_market" in str(exc)
    assert adapter.status()["error"] == "unsupported_binance_market"


def test_live_status_keeps_withdrawal_and_transfer_permissions_unknown_until_verified(monkeypatch):
    monkeypatch.setattr(settings, "live_trading_enabled", False)
    adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=True, environment="live", market="spot",
        api_key_ref="env:BINANCE_LIVE_API_KEY",
        api_secret_ref="env:BINANCE_LIVE_API_SECRET",
    ))
    monkeypatch.setattr(adapter, "_api_key", lambda: "masked-key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "masked-secret")
    def fake_request(method, path, signed=False, params=None):
        if path == "/api/v3/account":
            return {"canTrade": True, "balances": []}
        if path == "/sapi/v1/account/apiRestrictions":
            return {"error": "http_error", "status": 451}
        raise AssertionError("Unexpected Live request")
    monkeypatch.setattr(adapter, "_request", fake_request)
    status = adapter.status()
    assert status["connected"] is True
    assert status["permissions_verified"] is False
    assert status["withdrawal_permissions"] is None
    assert status["transfer_permissions"] is None
    assert status["execution_ready"] is False


def test_binance_credentials_are_separated_by_environment_and_market(tmp_path, monkeypatch):
    from app.services import credentials

    monkeypatch.setenv("TITAN_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "secret_key", "strong-test-secret-key-for-titan-" + "X" * 32)

    credentials.save_testnet_credentials("testnet-spot-key", "testnet-spot-secret", "spot")
    credentials.save_testnet_credentials("testnet-futures-key", "testnet-futures-secret", "futures")
    credentials.save_live_credentials("live-spot-key", "live-spot-secret", "spot")
    credentials.save_live_credentials("live-futures-key", "live-futures-secret", "futures")

    assert credentials.load_testnet_credentials("spot")["api_key"] == "testnet-spot-key"
    assert credentials.load_testnet_credentials("futures")["api_key"] == "testnet-futures-key"
    assert credentials.load_binance_credentials("live", "spot")["api_key"] == "live-spot-key"
    assert credentials.load_binance_credentials("live", "futures")["api_key"] == "live-futures-key"



def test_dedicated_live_adapter_rejects_testnet_configuration():
    try:
        BinanceLiveAdapter(BinanceConfig(environment="testnet", market="spot"))
        assert False, "Live adapter must reject Testnet configuration"
    except ValueError as exc:
        assert "requires_live_environment" in str(exc)


def test_futures_maintenance_brackets_are_signed_read_only_and_testnet_only(monkeypatch):
    adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=False, environment="testnet", market="futures",
    ))
    monkeypatch.setattr(adapter, "_api_key", lambda: "testnet-key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "testnet-secret")
    calls = []
    monkeypatch.setattr(adapter, "_request", lambda method, path, signed=False, params=None: (
        calls.append((method, path, signed, params)) or {
            "symbol": "BTCUSDT",
            "brackets": [
                {"bracket": 1, "initialLeverage": 125, "notionalFloor": "0",
                 "notionalCap": "50000", "maintMarginRatio": "0.004", "cum": "0"},
                {"bracket": 2, "initialLeverage": 100, "notionalFloor": "50000",
                 "notionalCap": "250000", "maintMarginRatio": "0.01", "cum": "300"},
            ],
        }
    ))
    result = adapter.get_futures_maintenance_brackets("BTC/USDT")
    assert result["ok"] is True
    assert result["source"] == "binance_futures_testnet_signed_read_only"
    assert result["maintenance_brackets"][1]["maintMarginRatio"] == 0.01
    assert result["no_orders_submitted"] is True
    assert calls == [("GET", "/fapi/v1/leverageBracket", True, {"symbol": "BTCUSDT"})]


def test_futures_maintenance_brackets_never_use_live_or_spot_credentials(monkeypatch):
    for config in (
        BinanceConfig(environment="live", market="futures"),
        BinanceConfig(environment="testnet", market="spot"),
    ):
        adapter = BinanceTestnetAdapter(config)
        monkeypatch.setattr(adapter, "_api_key", lambda: "key")
        monkeypatch.setattr(adapter, "_api_secret", lambda: "secret")
        try:
            adapter.get_futures_maintenance_brackets("BTCUSDT")
            assert False, "Only Futures Testnet bracket retrieval is permitted"
        except RuntimeError as exc:
            assert "testnet_futures_only" in str(exc)


def test_futures_maintenance_brackets_reject_missing_tier_schedule(monkeypatch):
    adapter = BinanceTestnetAdapter(BinanceConfig(environment="testnet", market="futures"))
    monkeypatch.setattr(adapter, "_api_key", lambda: "key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "secret")
    monkeypatch.setattr(adapter, "_request", lambda *args, **kwargs: [
        {"symbol": "BTCUSDT", "brackets": []},
    ])
    try:
        adapter.get_futures_maintenance_brackets("BTCUSDT")
        assert False, "An empty schedule must not be accepted"
    except ValueError as exc:
        assert "maintenance_brackets_required" in str(exc)


def test_futures_maintenance_brackets_accept_all_symbols_array_response(monkeypatch):
    adapter = BinanceTestnetAdapter(BinanceConfig(environment="testnet", market="futures"))
    monkeypatch.setattr(adapter, "_api_key", lambda: "key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "secret")
    monkeypatch.setattr(adapter, "_request", lambda *args, **kwargs: [
        {"symbol": "ETHUSDT", "brackets": [
            {"notionalFloor": 0, "notionalCap": 100000, "maintMarginRatio": 0.005, "cum": 0},
        ]},
        {"symbol": "BTCUSDT", "brackets": [
            {"notionalFloor": 0, "notionalCap": 50000, "maintMarginRatio": 0.004, "cum": 0},
        ]},
    ])
    result = adapter.get_futures_maintenance_brackets("BTCUSDT")
    assert result["symbol"] == "BTCUSDT"
    assert result["maintenance_brackets"][0]["notionalCap"] == 50000


def test_futures_maintenance_brackets_fail_closed_on_adjusted_notional_coefficient(monkeypatch):
    adapter = BinanceTestnetAdapter(BinanceConfig(environment="testnet", market="futures"))
    monkeypatch.setattr(adapter, "_api_key", lambda: "key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "secret")
    monkeypatch.setattr(adapter, "_request", lambda *args, **kwargs: {
        "symbol": "BTCUSDT", "notionalCoef": "1.5",
        "brackets": [{"notionalFloor": 0, "notionalCap": 50000,
                      "maintMarginRatio": 0.004, "cum": 0}],
    })
    try:
        adapter.get_futures_maintenance_brackets("BTCUSDT")
        assert False, "Adjusted user-specific tiers must not be used without verified coefficient semantics"
    except RuntimeError as exc:
        assert "adjusted_notional_coefficient_not_supported" in str(exc)


def test_testnet_environment_fallback_never_reuses_spot_keys_for_futures(monkeypatch):
    from app import star_app

    monkeypatch.setattr(star_app, "load_testnet_credentials", lambda market: {"configured": False})
    monkeypatch.setenv("BINANCE_TESTNET_MARKET", "spot")
    monkeypatch.setenv("BINANCE_TESTNET_API_KEY", "spot-key")
    monkeypatch.setenv("BINANCE_TESTNET_API_SECRET", "spot-secret")
    monkeypatch.delenv("BINANCE_TESTNET_FUTURES_API_KEY", raising=False)
    monkeypatch.delenv("BINANCE_TESTNET_FUTURES_API_SECRET", raising=False)
    adapter = star_app._get_binance_adapter("futures")
    assert adapter.config.api_key_ref is None
    assert adapter.config.api_secret_ref is None
    assert adapter.config.enabled is False


def test_testnet_futures_environment_specific_keys_are_selected(monkeypatch):
    from app import star_app

    monkeypatch.setattr(star_app, "load_testnet_credentials", lambda market: {"configured": False})
    monkeypatch.setenv("BINANCE_TESTNET_FUTURES_API_KEY", "futures-key")
    monkeypatch.setenv("BINANCE_TESTNET_FUTURES_API_SECRET", "futures-secret")
    adapter = star_app._get_binance_adapter("futures")
    assert adapter.config.api_key_ref == "env:BINANCE_TESTNET_FUTURES_API_KEY"
    assert adapter.config.api_secret_ref == "env:BINANCE_TESTNET_FUTURES_API_SECRET"
    assert adapter.config.enabled is True



def test_supervised_worker_does_not_reuse_spot_testnet_environment_keys_for_futures(monkeypatch):
    monkeypatch.setattr(execution_module, "load_testnet_credentials", lambda market: {"configured": False})
    monkeypatch.setenv("BINANCE_TESTNET_MARKET", "spot")
    monkeypatch.setenv("BINANCE_TESTNET_API_KEY", "spot-key")
    monkeypatch.setenv("BINANCE_TESTNET_API_SECRET", "spot-secret")
    monkeypatch.delenv("BINANCE_TESTNET_FUTURES_API_KEY", raising=False)
    monkeypatch.delenv("BINANCE_TESTNET_FUTURES_API_SECRET", raising=False)
    state = SimpleNamespace(account_target="testnet", market_type="futures")
    adapter = binance_execution_service.adapter_for(state)
    assert adapter.config.enabled is False
    assert adapter.config.api_key_ref is None
    assert adapter.config.api_secret_ref is None


def test_supervised_worker_uses_market_specific_futures_testnet_environment_keys(monkeypatch):
    monkeypatch.setattr(execution_module, "load_testnet_credentials", lambda market: {"configured": False})
    monkeypatch.setenv("BINANCE_TESTNET_MARKET", "spot")
    monkeypatch.setenv("BINANCE_TESTNET_API_KEY", "spot-key")
    monkeypatch.setenv("BINANCE_TESTNET_API_SECRET", "spot-secret")
    monkeypatch.setenv("BINANCE_TESTNET_FUTURES_API_KEY", "futures-key")
    monkeypatch.setenv("BINANCE_TESTNET_FUTURES_API_SECRET", "futures-secret")
    state = SimpleNamespace(account_target="testnet", market_type="futures")
    adapter = binance_execution_service.adapter_for(state)
    assert adapter.config.enabled is True
    assert adapter.config.api_key_ref == "env:BINANCE_TESTNET_FUTURES_API_KEY"
    assert adapter.config.api_secret_ref == "env:BINANCE_TESTNET_FUTURES_API_SECRET"


def test_supervised_worker_routes_live_credentials_to_live_endpoints(monkeypatch):
    monkeypatch.setattr(execution_module, "load_binance_credentials", lambda *args: {
        "configured": True, "api_key": "live-key", "api_secret": "live-secret",
    })
    monkeypatch.setattr(settings, "live_trading_enabled", True)
    state = SimpleNamespace(account_target="live", market_type="spot", live_confirmed_by_user=False)
    adapter = binance_execution_service.adapter_for(state, live_worker_ready=False)
    assert adapter.config.environment == "live"
    assert adapter.config.market == "spot"
    assert adapter.config.api_key_ref == "stored:live:spot:api_key"
    assert adapter._base_url() == SPOT_LIVE_BASE


def test_execution_service_rejects_live_without_explicit_user_confirmation(monkeypatch):
    monkeypatch.setattr(settings, "live_trading_enabled", True)
    state = SimpleNamespace(account_target="live", market_type="spot", live_trading_enabled=True, live_confirmed_by_user=False)
    class FakeDB:
        def get(self, model, ident):
            return state
        def execute(self, *args, **kwargs):
            raise AssertionError("No order lookup should occur before Live confirmation")
    result = binance_execution_service.execute_order(
        FakeDB(), symbol="BTCUSDT", side="BUY", order_type="MARKET",
        quantity=0.001, idempotency_key="live-confirm-test-0001",
    )
    assert result["ok"] is False
    assert result["sent_to_exchange"] is False
    assert result["error"] == "live_requires_active_worker_and_user_confirmation"


def test_live_adapter_transport_allows_signed_read_only_account_get(monkeypatch):
    import io
    import json
    import time
    adapter = BinanceLiveAdapter(BinanceConfig(
        enabled=True, environment="live", market="spot",
        api_key_ref="env:BINANCE_LIVE_API_KEY",
        api_secret_ref="env:BINANCE_LIVE_API_SECRET",
    ))
    monkeypatch.setattr(adapter, "_api_key", lambda: "masked-key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "masked-secret")
    calls = []
    def fake_urlopen(request, timeout=15):
        calls.append((request.full_url, request.method, timeout))
        if request.full_url == SPOT_LIVE_BASE + "/api/v3/time":
            return io.BytesIO(json.dumps({"serverTime": int(time.time() * 1000)}).encode())
        return io.BytesIO(b'{"canTrade":true,"balances":[]}')
    monkeypatch.setattr("app.integrations.binance_adapter.urllib.request.urlopen", fake_urlopen)
    result = adapter.get_account()
    assert result["canTrade"] is True
    assert calls[0][0] == SPOT_LIVE_BASE + "/api/v3/time"
    assert calls[1][0].startswith(SPOT_LIVE_BASE + "/api/v3/account?")
    assert calls[1][1] == "GET"


def test_testnet_cancel_order_uses_signed_delete_and_exchange_order_identifier(monkeypatch):
    adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=True, environment="testnet", market="spot",
    ))
    monkeypatch.setattr(adapter, "_api_key", lambda: "testnet-key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "testnet-secret")
    calls = []
    def fake_request(method, path, signed=False, params=None):
        calls.append((method, path, signed, params))
        return {"symbol": "BTCUSDT", "orderId": 123, "status": "CANCELED",
                "executedQty": "0", "origQty": "0.001"}
    monkeypatch.setattr(adapter, "_request", fake_request)
    result = adapter.cancel_order("BTC/USDT", order_id=123, client_order_id="titan-client-123")
    assert result["ok"] is True
    assert result["sent_to_exchange"] is True
    assert calls == [("DELETE", "/api/v3/order", True, {
        "symbol": "BTCUSDT", "orderId": 123,
        "origClientOrderId": "titan-client-123",
    })]


def test_live_status_is_execution_ready_after_user_approval_and_permission_checks(monkeypatch):
    monkeypatch.setattr(settings, "live_trading_enabled", False)
    adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=True, environment="live", market="spot",
        live_confirmed_by_user=True, live_worker_ready=True,
    ))
    monkeypatch.setattr(adapter, "_api_key", lambda: "masked-key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "masked-secret")
    calls = []
    def fake_request(method, path, signed=False, params=None):
        calls.append((method, path, signed))
        if path == "/api/v3/account":
            return {"canTrade": True, "balances": []}
        if path == "/sapi/v1/account/apiRestrictions":
            return {"ipRestrict": True, "ipList": ["203.0.113.10"],
                    "enableSpotAndMarginTrading": True,
                    "enableWithdrawals": False, "enableInternalTransfer": False,
                    "permitsUniversalTransfer": False}
        raise AssertionError("Unexpected Live request")
    monkeypatch.setattr(adapter, "_request", fake_request)
    status = adapter.status()
    assert status["connected"] is True
    assert status["trade_permission"] is True
    assert status["permissions_verified"] is True
    assert status["execution_ready"] is True
    assert status["live_blocked"] is False
    assert calls == [("GET", "/api/v3/account", True),
                     ("GET", "/sapi/v1/account/apiRestrictions", True)]


def test_live_adapter_does_not_require_legacy_geo_or_kyc_flags(monkeypatch):
    monkeypatch.setattr(settings, "live_trading_enabled", True)
    adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=True, environment="live", market="spot",
        live_confirmed_by_user=True, live_worker_ready=True,
    ))
    monkeypatch.setattr(adapter, "_api_key", lambda: "masked-key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "masked-secret")
    assert adapter._execution_ready() is None


def test_futures_hedge_mode_routes_open_and_close_orders_to_correct_position_leg(monkeypatch):
    adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=True, environment="testnet", market="futures",
    ))
    monkeypatch.setattr(adapter, "_request", lambda method, path, signed=False, params=None: {
        "dualSidePosition": True,
    })
    cases = [
        ("BUY", False, "LONG", {"positionSide": "LONG"}),
        ("SELL", False, "SHORT", {"positionSide": "SHORT"}),
        ("SELL", True, "LONG", {"positionSide": "LONG"}),
        ("BUY", True, "SHORT", {"positionSide": "SHORT"}),
    ]
    for side, reduce_only, position_side, expected in cases:
        result = adapter._futures_position_order_params(
            side=side, reduce_only=reduce_only, position_side=position_side,
        )
        assert result == expected
        assert "reduceOnly" not in result


def test_futures_one_way_close_uses_reduce_only_without_position_side(monkeypatch):
    adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=True, environment="testnet", market="futures",
    ))
    monkeypatch.setattr(adapter, "_request", lambda method, path, signed=False, params=None: {
        "dualSidePosition": False,
    })
    close_long = adapter._futures_position_order_params(
        side="SELL", reduce_only=True, position_side="LONG",
    )
    close_short = adapter._futures_position_order_params(
        side="BUY", reduce_only=True, position_side="SHORT",
    )
    open_long = adapter._futures_position_order_params(
        side="BUY", reduce_only=False, position_side="LONG",
    )
    assert close_long == {"reduceOnly": "true"}
    assert close_short == {"reduceOnly": "true"}
    assert open_long == {}
    assert "positionSide" not in close_long


def test_futures_position_mode_lookup_failure_blocks_order_parameter_generation(monkeypatch):
    adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=True, environment="testnet", market="futures",
    ))
    monkeypatch.setattr(adapter, "_request", lambda *args, **kwargs: {
        "error": "signed_request_failed", "status": 401,
    })
    result = adapter._futures_position_order_params(
        side="SELL", reduce_only=True, position_side="LONG",
    )
    assert result["error"] == "futures_position_mode_unavailable"


def test_futures_position_side_and_order_direction_must_match(monkeypatch):
    adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=True, environment="testnet", market="futures",
    ))
    monkeypatch.setattr(adapter, "_request", lambda *args, **kwargs: {
        "dualSidePosition": True,
    })
    result = adapter._futures_position_order_params(
        side="BUY", reduce_only=True, position_side="LONG",
    )
    assert result["error"] == "futures_order_side_position_side_mismatch"
    assert result["position_side"] == "LONG"
    assert result["expected_order_side"] == "SELL"


@pytest.mark.parametrize(
    ("hedge_mode", "expected_position_params"),
    [
        (True, {"positionSide": "LONG"}),
        (False, {"reduceOnly": "true"}),
    ],
)
def test_futures_reduce_only_submission_uses_exchange_position_mode_parameters(
    monkeypatch, hedge_mode, expected_position_params,
):
    adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=True, environment="testnet", market="futures",
    ))
    monkeypatch.setattr(adapter, "_execution_ready", lambda: None)
    monkeypatch.setattr(adapter, "get_account", lambda: {
        "canTrade": True, "availableBalance": "1000",
    })
    monkeypatch.setattr(adapter, "_symbol_filters", lambda symbol: {
        "avgPriceMins": 0, "stepSize": "0.001", "minQty": "0.001",
        "maxQty": "100", "minNotional": "5",
    })
    monkeypatch.setattr(adapter, "_market_price", lambda symbol: 100.0)
    monkeypatch.setattr(adapter, "get_open_orders", lambda symbol=None: [])
    monkeypatch.setattr(adapter, "_open_order_conduct_veto", lambda *args, **kwargs: None)
    monkeypatch.setattr(adapter.gateway, "validate", lambda **kwargs: SimpleNamespace(
        ok=True, normalized={}, to_dict=lambda: {},
    ))

    calls = []
    def fake_request(method, path, signed=False, params=None):
        calls.append((method, path, signed, dict(params or {})))
        if method == "GET" and path == "/fapi/v1/positionSide/dual":
            return {"dualSidePosition": hedge_mode}
        if method == "POST" and path == "/fapi/v1/order":
            return {
                "symbol": "BTCUSDT", "orderId": 987, "status": "NEW",
                "executedQty": "0", "avgPrice": "0",
                "clientOrderId": (params or {}).get("newClientOrderId"),
            }
        raise AssertionError(f"Unexpected Binance request: {method} {path}")

    monkeypatch.setattr(adapter, "_request", fake_request)
    result = adapter.place_order(
        "BTCUSDT", "SELL", "MARKET", 0.02,
        leverage=2.0, reduce_only=True,
        idempotency_key="futures-hedge-close-0001",
        position_side="LONG",
    )

    assert result["ok"] is True
    assert result["sent_to_exchange"] is True
    request = next(call for call in calls if call[0] == "POST")
    params = request[3]
    assert params["side"] == "SELL"
    assert params["quantity"] == "0.02"
    for key, value in expected_position_params.items():
        assert params[key] == value
    if hedge_mode:
        assert "reduceOnly" not in params
    else:
        assert "positionSide" not in params


def test_futures_order_submission_stops_when_position_mode_cannot_be_verified(monkeypatch):
    adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=True, environment="testnet", market="futures",
    ))
    monkeypatch.setattr(adapter, "_execution_ready", lambda: None)
    monkeypatch.setattr(adapter, "get_account", lambda: {
        "canTrade": True, "availableBalance": "1000",
    })
    calls = []

    def fake_request(method, path, signed=False, params=None):
        calls.append((method, path))
        return {"error": "position_mode_unavailable"}

    monkeypatch.setattr(adapter, "_request", fake_request)
    result = adapter.place_order(
        "BTCUSDT", "SELL", "MARKET", 0.02,
        leverage=2.0, reduce_only=True, position_side="LONG",
        idempotency_key="futures-mode-unavailable-0001",
    )
    assert result["ok"] is False
    assert result["sent_to_exchange"] is False
    assert result["error"] == "futures_position_mode_unavailable"
    assert calls == [("GET", "/fapi/v1/positionSide/dual")]


def test_futures_position_mode_cache_is_scoped_by_key_and_expires(monkeypatch):
    from app.integrations import binance_adapter as module

    monkeypatch.setattr(module, "_FUTURES_POSITION_MODE_CACHE", {})
    clock = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    calls = []

    first = BinanceTestnetAdapter(BinanceConfig(
        enabled=True, environment="testnet", market="futures",
    ))
    first_key = ["futures-key-a"]
    monkeypatch.setattr(first, "_api_key", lambda: first_key[0])
    monkeypatch.setattr(first, "_request", lambda *args, **kwargs: (
        calls.append((args, kwargs)) or {"dualSidePosition": True}
    ))

    assert first._get_futures_position_mode() == {
        "dualSidePosition": True, "cached": False,
    }
    assert first._get_futures_position_mode() == {
        "dualSidePosition": True, "cached": True,
    }
    assert len(calls) == 1

    same_key_adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=True, environment="testnet", market="futures",
    ))
    monkeypatch.setattr(same_key_adapter, "_api_key", lambda: "futures-key-a")
    monkeypatch.setattr(same_key_adapter, "_request", lambda *args, **kwargs: (
        calls.append((args, kwargs)) or {"dualSidePosition": False}
    ))
    assert same_key_adapter._get_futures_position_mode()["dualSidePosition"] is True
    assert len(calls) == 1

    other_key_adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=True, environment="testnet", market="futures",
    ))
    monkeypatch.setattr(other_key_adapter, "_api_key", lambda: "futures-key-b")
    monkeypatch.setattr(other_key_adapter, "_request", lambda *args, **kwargs: (
        calls.append((args, kwargs)) or {"dualSidePosition": False}
    ))
    assert other_key_adapter._get_futures_position_mode() == {
        "dualSidePosition": False, "cached": False,
    }
    assert len(calls) == 2

    clock[0] += module._FUTURES_POSITION_MODE_TTL_SECONDS + 1
    assert first._get_futures_position_mode() == {
        "dualSidePosition": True, "cached": False,
    }
    assert len(calls) == 3


def test_futures_position_mode_cache_never_caches_missing_key_or_failed_read(monkeypatch):
    from app.integrations import binance_adapter as module

    monkeypatch.setattr(module, "_FUTURES_POSITION_MODE_CACHE", {})
    adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=True, environment="testnet", market="futures",
    ))
    monkeypatch.setattr(adapter, "_api_key", lambda: None)
    calls = []
    monkeypatch.setattr(adapter, "_request", lambda *args, **kwargs: (
        calls.append(1) or {"dualSidePosition": False}
    ))
    adapter._get_futures_position_mode()
    adapter._get_futures_position_mode()
    assert len(calls) == 2
    assert module._FUTURES_POSITION_MODE_CACHE == {}

    monkeypatch.setattr(adapter, "_api_key", lambda: "futures-key")
    failures = []
    monkeypatch.setattr(adapter, "_request", lambda *args, **kwargs: (
        failures.append(1) or {"error": "signed_read_failed", "status": 401}
    ))
    first = adapter._get_futures_position_mode()
    second = adapter._get_futures_position_mode()
    assert first["error"] == "signed_read_failed"
    assert second["error"] == "signed_read_failed"
    assert len(failures) == 2
    assert module._FUTURES_POSITION_MODE_CACHE == {}


def test_live_cancel_rechecks_least_privilege_before_exchange_write(monkeypatch):
    adapter = BinanceLiveAdapter(BinanceConfig(
        enabled=True, environment="live", market="spot",
        live_confirmed_by_user=True, live_worker_ready=True,
    ))
    monkeypatch.setattr(adapter, "_api_key", lambda: "live-key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "live-secret")
    calls = []

    def fake_request(method, path, signed=False, params=None):
        calls.append((method, path, signed))
        if path == "/sapi/v1/account/apiRestrictions":
            return {
                "ipRestrict": True, "ipList": ["203.0.113.10"],
                "enableSpotAndMarginTrading": True, "enableWithdrawals": False,
                "enableInternalTransfer": False, "permitsUniversalTransfer": False,
                "enableUniversalTransfer": False,
            }
        if path == "/api/v3/order":
            return {"symbol": "BTCUSDT", "orderId": 123, "status": "CANCELED"}
        raise AssertionError("Unexpected Live endpoint")

    monkeypatch.setattr(adapter, "_request", fake_request)
    result = adapter.cancel_order("BTCUSDT", order_id=123)
    assert result["ok"] is True
    assert result["sent_to_exchange"] is True
    assert calls == [
        ("GET", "/sapi/v1/account/apiRestrictions", True),
        ("DELETE", "/api/v3/order", True),
    ]


def test_live_cancel_fails_closed_when_withdrawal_permission_is_present(monkeypatch):
    adapter = BinanceLiveAdapter(BinanceConfig(
        enabled=True, environment="live", market="spot",
        live_confirmed_by_user=True, live_worker_ready=True,
    ))
    monkeypatch.setattr(adapter, "_api_key", lambda: "live-key")
    monkeypatch.setattr(adapter, "_api_secret", lambda: "live-secret")
    calls = []

    def fake_request(method, path, signed=False, params=None):
        calls.append((method, path, signed))
        return {
            "ipRestrict": True, "ipList": ["203.0.113.10"],
            "enableSpotAndMarginTrading": True, "enableWithdrawals": True,
            "enableInternalTransfer": False, "permitsUniversalTransfer": False,
        }

    monkeypatch.setattr(adapter, "_request", fake_request)
    result = adapter.cancel_order("BTCUSDT", order_id=123)
    assert result["ok"] is False
    assert result["sent_to_exchange"] is False
    assert result["error"] == "live_api_restrictions_not_verified"
    assert result["details"] == "live_api_key_has_withdrawal_or_transfer_permissions"
    assert calls == [("GET", "/sapi/v1/account/apiRestrictions", True)]
