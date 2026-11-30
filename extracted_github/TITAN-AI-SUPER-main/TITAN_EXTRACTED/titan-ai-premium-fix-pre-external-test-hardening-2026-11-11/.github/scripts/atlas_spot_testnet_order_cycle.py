#!/usr/bin/env python3
"""One-shot Binance Spot Testnet market BUY -> SELL lifecycle verification.

This script refuses every environment except the exact Spot Testnet endpoint.
It never reads Live credentials, never uses Live endpoints, and never transfers
or withdraws funds. It only trades BTCUSDT with a capped quote notional.
"""
from __future__ import annotations

import json
import os
import uuid
from decimal import Decimal, ROUND_DOWN, ROUND_UP

from app.integrations.binance_adapter import BinanceConfig, BinanceTestnetAdapter

SYMBOL = "BTCUSDT"
QUOTE_BUDGET = Decimal("25")
MAX_NOTIONAL = Decimal("100")
ALLOWED_BASE = "https://testnet.binance.vision"


def emit(**data):
    print(json.dumps(data, sort_keys=True, default=str), flush=True)


def require(condition: bool, message: str):
    if not condition:
        raise RuntimeError(message)


def balance(account: dict, asset: str) -> Decimal:
    rows = account.get("balances")
    require(isinstance(rows, list), "spot_balances_unavailable")
    row = next((x for x in rows if str(x.get("asset", "")).upper() == asset), {})
    return Decimal(str(row.get("free", "0") or "0"))


def filters_for(adapter):
    info = adapter.get_exchange_info(SYMBOL)
    require(isinstance(info, dict) and "error" not in info, "exchange_info_unavailable")
    rows = [x for x in info.get("symbols", []) if x.get("symbol") == SYMBOL]
    require(len(rows) == 1 and rows[0].get("status") == "TRADING", "symbol_not_trading")
    filters = {x.get("filterType"): x for x in rows[0].get("filters", [])}
    market_lot = filters.get("MARKET_LOT_SIZE") or {}
    regular_lot = filters.get("LOT_SIZE") or {}
    lot = market_lot if Decimal(str(market_lot.get("stepSize", "0") or "0")) > 0 else regular_lot
    step = Decimal(str(lot.get("stepSize", "0")))
    min_qty = Decimal(str(lot.get("minQty", "0") or regular_lot.get("minQty", "0")))
    max_qty = Decimal(str(lot.get("maxQty", "0") or regular_lot.get("maxQty", "0")))
    min_notional_filter = filters.get("NOTIONAL") or filters.get("MIN_NOTIONAL") or {}
    min_notional = Decimal(str(min_notional_filter.get("minNotional", min_notional_filter.get("notional", "0")) or "0"))
    if min_notional_filter.get("applyMinToMarket") is False or min_notional_filter.get("applyToMarket") is False:
        min_notional = Decimal("0")
    require(step > 0 and min_qty > 0, "market_lot_filters_invalid")
    return step, min_qty, max_qty, min_notional


def settle_market_order(adapter, result: dict) -> tuple[bool, dict]:
    response = result.get("response") if isinstance(result, dict) else None
    if not isinstance(response, dict):
        return False, {}
    status = str(response.get("status", "")).upper()
    if status == "FILLED":
        return Decimal(str(response.get("executedQty", "0"))) > 0, response
    # A market order should fill immediately. If Binance reports a live or
    # partial order, cancel only this run's exact order ID and reconcile it.
    order_id = response.get("orderId")
    if order_id is not None and status in {"NEW", "PARTIALLY_FILLED"}:
        adapter.cancel_order(SYMBOL, order_id=order_id)
        settled = adapter.get_order(SYMBOL, order_id=order_id)
        if isinstance(settled, dict) and settled.get("status") in {"FILLED", "CANCELED", "EXPIRED"}:
            try:
                return Decimal(str(settled.get("executedQty", "0"))) > 0, settled
            except Exception:
                return False, settled
    return False, response


def main() -> int:
    require(os.getenv("ATLAS_BINANCE_TESTNET_ORDER_CYCLE_APPROVED") == "YES",
            "explicit_testnet_cycle_gate_missing")
    key = os.getenv("BINANCE_TESTNET_API_KEY", "").strip()
    secret = os.getenv("BINANCE_TESTNET_API_SECRET", "").strip()
    require(bool(key and secret), "spot_testnet_credentials_missing")

    adapter = BinanceTestnetAdapter(BinanceConfig(
        enabled=True,
        environment="testnet",
        market="spot",
        api_key_ref="env:BINANCE_TESTNET_API_KEY",
        api_secret_ref="env:BINANCE_TESTNET_API_SECRET",
    ))
    base_url = adapter._base_url()
    require(base_url == ALLOWED_BASE, "refusing_non_spot_testnet_endpoint")
    require(adapter.config.environment == "testnet" and adapter.config.market == "spot",
            "refusing_non_spot_testnet_configuration")

    step, min_qty, max_qty, min_notional = filters_for(adapter)
    price = Decimal(str(adapter._market_price(SYMBOL)))
    require(price > 0, "invalid_reference_price")
    target_notional = max(QUOTE_BUDGET, min_notional * Decimal("1.10"))
    require(target_notional <= MAX_NOTIONAL, "exchange_minimum_exceeds_test_budget")
    raw_qty = target_notional / price
    quantity = (raw_qty / step).to_integral_value(rounding=ROUND_UP) * step
    require(quantity >= min_qty, "calculated_quantity_below_minimum")
    require(max_qty <= 0 or quantity <= max_qty, "calculated_quantity_above_market_maximum")
    estimated_notional = quantity * price
    require(min_notional <= 0 or estimated_notional >= min_notional, "calculated_notional_below_exchange_minimum")
    require(estimated_notional <= MAX_NOTIONAL, "calculated_notional_exceeds_safety_cap")

    account = adapter.get_account()
    require(isinstance(account, dict) and "error" not in account, "signed_spot_account_check_failed")
    require(account.get("canTrade") is True, "binance_account_canTrade_false")
    open_orders = adapter.get_open_orders(SYMBOL)
    require(isinstance(open_orders, list), "open_orders_state_unavailable")
    require(len(open_orders) == 0, "preexisting_open_orders_for_symbol_refusing_to_touch_them")

    base_asset, quote_asset = adapter._base_quote_assets(SYMBOL)
    baseline_base = balance(account, base_asset)
    baseline_quote = balance(account, quote_asset)
    require(baseline_quote >= estimated_notional * Decimal("1.02"),
            "insufficient_free_quote_balance_for_test_order")

    permission = adapter.validate_testnet_trade_permission(SYMBOL)
    require(permission.get("ok") is True and permission.get("verified") is True,
            "spot_testnet_trade_permission_not_verified")

    # Recheck the account and open-order state immediately before the first order.
    account = adapter.get_account()
    require(isinstance(account, dict) and account.get("canTrade") is True,
            "account_state_changed_before_buy")
    require(balance(account, base_asset) == baseline_base, "base_balance_changed_before_buy")
    require(len(adapter.get_open_orders(SYMBOL)) == 0, "open_orders_changed_before_buy")

    cycle_id = uuid.uuid4().hex[:16]
    buy = adapter.place_order(
        SYMBOL, "BUY", "MARKET", float(quantity),
        idempotency_key="atlas-testnet-buy-" + cycle_id,
    )
    buy_filled, buy_response = settle_market_order(adapter, buy)
    if not buy_filled:
        emit(ok=False, stage="buy", error="buy_not_confirmed_filled",
             adapter_error=buy.get("error"), exchange_status=buy_response.get("status"),
             order_submitted=bool(buy.get("sent_to_exchange")), endpoint=base_url)
        return 2

    executed = Decimal(str(buy_response.get("executedQty", "0")))
    after_buy = adapter.get_account()
    require(isinstance(after_buy, dict) and "error" not in after_buy,
            "cannot_reconcile_buy_balance_do_not_guess_sell_quantity")
    acquired = balance(after_buy, base_asset) - baseline_base
    require(acquired > 0, "buy_fill_not_visible_in_free_base_balance")
    require(acquired <= executed and acquired >= executed * Decimal("0.98"),
            "unexpected_base_balance_delta_after_buy_manual_reconciliation_required")
    sell_qty = (acquired / step).to_integral_value(rounding=ROUND_DOWN) * step
    require(sell_qty >= min_qty, "net_acquired_quantity_below_sell_minimum")
    sell_estimate = sell_qty * Decimal(str(adapter._market_price(SYMBOL)))
    require(min_notional <= 0 or sell_estimate >= min_notional,
            "net_acquired_quantity_below_sell_minimum_notional")
    require(sell_estimate <= MAX_NOTIONAL, "sell_notional_exceeds_safety_cap")

    # Sell only the base-asset increase attributable to this run; never touch
    # the account's pre-existing BTC balance.
    sell = adapter.place_order(
        SYMBOL, "SELL", "MARKET", float(sell_qty),
        idempotency_key="atlas-testnet-sell-" + cycle_id,
    )
    sell_filled, sell_response = settle_market_order(adapter, sell)
    if not sell_filled:
        emit(ok=False, stage="sell", error="sell_not_confirmed_filled",
             buy_order_id=buy_response.get("orderId"),
             sell_adapter_error=sell.get("error"),
             sell_exchange_status=sell_response.get("status"),
             acquired_base=str(acquired), sell_quantity=str(sell_qty),
             manual_testnet_reconciliation_required=True, endpoint=base_url)
        return 3

    final_account = adapter.get_account()
    require(isinstance(final_account, dict) and "error" not in final_account,
            "final_account_reconciliation_failed")
    final_base = balance(final_account, base_asset)
    residual = final_base - baseline_base
    final_open_orders = adapter.get_open_orders(SYMBOL)
    require(isinstance(final_open_orders, list), "final_open_orders_unavailable")
    require(len(final_open_orders) == 0, "residual_open_orders_after_cycle")
    require(abs(residual) <= step * Decimal("1.1"), "residual_base_position_after_cycle")

    emit(
        ok=True,
        environment="BINANCE_SPOT_TESTNET",
        endpoint=base_url,
        symbol=SYMBOL,
        buy_order_id=buy_response.get("orderId"),
        sell_order_id=sell_response.get("orderId"),
        buy_status=buy_response.get("status"),
        sell_status=sell_response.get("status"),
        buy_executed_base=str(executed),
        sell_executed_base=str(sell_response.get("executedQty")),
        estimated_buy_notional_usdt=str(estimated_notional),
        residual_base_delta=str(residual),
        open_orders_after=len(final_open_orders),
        order_cycle="BUY_FILLED_THEN_SELL_FILLED",
        live_endpoint_used=False,
        live_credentials_read=False,
        transfers_or_withdrawals=False,
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        emit(ok=False, stage="preflight_or_reconciliation", error=str(exc)[:240],
             live_endpoint_used=False, live_credentials_read=False,
             transfers_or_withdrawals=False)
        raise SystemExit(1)
