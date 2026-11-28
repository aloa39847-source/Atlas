"""One controlled Binance USD-M Futures Demo open/close cycle through Atlas worker code.

This is an explicitly invoked integration smoke, not a live-trading worker.
It uses an ephemeral database, refuses to touch accounts with existing
positions/open orders, caps initial margin at the configured $30 and leverage
at 2x, submits one MARKET entry, then closes only the recorded filled position
through the normal BinanceExecutionService + worker close path. It never
submits withdrawals, transfers, or Live orders.
"""
from __future__ import annotations

import json
import math
import os
import sys
import uuid

from sqlalchemy import select

from app.core.config import settings
from app.models import db as dbmod
from app.models.entities import OrderRecord, PositionRecord, SystemState
from app.services.core_service import core_service
from app.services.binance_execution import binance_execution_service
from app.services.binance_trading_worker import (
    _account_equity,
    _close_position,
    _open_signal,
)

SYMBOL = "BTCUSDT"
TARGET = "testnet"
MARKET = "futures"
LEVERAGE = 2


def abort(reason: str, **details) -> None:
    print(json.dumps({"ok": False, "stage": reason, **details}, sort_keys=True, default=str))
    raise SystemExit(2)


def main() -> int:
    if settings.max_futures_trade_margin > 30.0 + 1e-9:
        abort("configured_margin_cap_exceeds_user_limit",
              configured_margin_cap=settings.max_futures_trade_margin)
    if settings.max_leverage_cap > 10.0 + 1e-9:
        abort("configured_leverage_cap_exceeds_release_limit",
              configured_leverage_cap=settings.max_leverage_cap)
    if not os.getenv("BINANCE_TESTNET_FUTURES_API_KEY") or not os.getenv("BINANCE_TESTNET_FUTURES_API_SECRET"):
        abort("futures_demo_credentials_missing")

    dbmod.init_db()
    db = dbmod.SessionLocal()
    opened = None
    position = None
    close_result = None
    adapter = None
    try:
        core_service.ensure_bootstrap(db)
        state = db.get(SystemState, 1)
        if state is None:
            abort("system_state_missing")
        # This database is unique to this one-off run; never connect to the app's
        # persistent database or change the user's dashboard state.
        state.account_target = TARGET
        state.environment_mode = "demo"
        state.market_type = MARKET
        state.bot_run_state = "running"
        state.autonomous_enabled = True
        state.emergency_stop = False
        state.live_trading_enabled = False
        state.live_confirmed_by_user = False
        limits = dict(state.risk_limits or {})
        limits.update({
            "trading_paused": False,
            "max_open_positions_cap": 1,
            "max_portfolio_exposure_multiple": 1.0,
            "max_leverage_cap": LEVERAGE,
        })
        state.risk_limits = limits
        db.add(state)
        db.commit()

        adapter = binance_execution_service.adapter_for(state)
        preflight = binance_execution_service.preflight(db)
        if not preflight.get("ready"):
            abort("atlas_futures_demo_preflight_failed", preflight=preflight)

        # Never layer this test on top of an existing exchange exposure.
        account = adapter.get_account()
        if not isinstance(account, dict) or account.get("error"):
            abort("futures_demo_account_read_failed", response=account)
        remote_positions = [
            row for row in account.get("positions", [])
            if str(row.get("symbol", "")).upper() == SYMBOL
            and abs(float(row.get("positionAmt", 0) or 0)) > 1e-10
        ]
        if remote_positions:
            abort("existing_btcusdt_futures_position_detected", positions=remote_positions)
        remote_orders = adapter.get_open_orders(SYMBOL)
        if not isinstance(remote_orders, list):
            abort("futures_demo_open_orders_unavailable")
        if remote_orders:
            abort("existing_btcusdt_open_orders_detected", count=len(remote_orders))
        local_positions = db.execute(select(PositionRecord).where(
            PositionRecord.environment_mode == TARGET,
            PositionRecord.market_type == MARKET,
            PositionRecord.shadow.is_(False),
            PositionRecord.status == "open",
        )).scalars().all()
        local_pending = db.execute(select(OrderRecord).where(
            OrderRecord.environment_mode == TARGET,
            OrderRecord.market_type == MARKET,
            OrderRecord.shadow.is_(False),
            OrderRecord.status.in_(["pending", "new", "submitted", "partially_filled", "unknown"]),
        )).scalars().all()
        if local_positions or local_pending:
            abort("ephemeral_database_not_clean",
                  open_positions=len(local_positions), pending_orders=len(local_pending))

        available, equity = _account_equity(adapter, MARKET)
        if not all(math.isfinite(x) and x > 0 for x in (available, equity)):
            abort("futures_demo_balance_invalid", available=available, equity=equity)
        price = float(adapter._market_price(SYMBOL))
        if not math.isfinite(price) or price <= 0:
            abort("btc_reference_price_invalid", price=price)

        # A deterministic test signal is passed through the same risk sizing,
        # exchange filters, gateway, durable order ledger and adapter as the
        # supervised worker. It is not an AI signal or a Live trade.
        signal = {
            "symbol": SYMBOL,
            "action": "long",
            "confidence": 0.99,
            "mark_price": price,
            "entry_price": price,
            "stop_loss": price * 0.99,
            "take_profit": price * 1.01,
            "leverage": LEVERAGE,
            "strategy": "controlled_futures_demo_roundtrip",
            "decision_id": f"demo-roundtrip-{uuid.uuid4().hex[:12]}",
        }
        _open_signal(
            db, adapter, signal, TARGET, MARKET, available, equity,
            limits, current_exposure=0.0, open_count=0,
        )
        db.expire_all()
        opened = db.execute(select(OrderRecord).where(
            OrderRecord.environment_mode == TARGET,
            OrderRecord.market_type == MARKET,
            OrderRecord.shadow.is_(False),
        ).order_by(OrderRecord.id.desc())).scalars().first()
        position = db.execute(select(PositionRecord).where(
            PositionRecord.environment_mode == TARGET,
            PositionRecord.market_type == MARKET,
            PositionRecord.shadow.is_(False),
            PositionRecord.status == "open",
        ).order_by(PositionRecord.id.desc())).scalars().first()
        if opened is None or position is None or float(position.quantity or 0) <= 0:
            abort("atlas_worker_entry_did_not_create_a_filled_position",
                  latest_order_status=getattr(opened, "status", None),
                  latest_order_reason=getattr(opened, "reason", None))
        if opened.status not in {"filled", "partially_filled"}:
            abort("entry_fill_not_confirmed", order_status=opened.status)
        entry_price = float(position.entry_avg_price or 0)
        notional = float(position.quantity) * entry_price
        margin = notional / float(position.leverage or LEVERAGE)
        if notional <= 0 or margin > settings.max_futures_trade_margin + 1e-6:
            # Position is already open; immediately attempt the one permitted
            # close through the supervised close path, then fail this test.
            close_result = _close_position(
                db, adapter, position, float(adapter._market_price(SYMBOL)),
                TARGET, MARKET, exit_reason="margin_cap_guard_close",
            )
            abort("opened_position_exceeded_margin_guard",
                  notional=notional, estimated_margin=margin,
                  close_result=close_result)

        # Close the exact local position using the worker's normal reduce-only
        # close logic (position identity + correct one-way/hedge parameters).
        close_result = _close_position(
            db, adapter, position, float(adapter._market_price(SYMBOL)),
            TARGET, MARKET, exit_reason="controlled_demo_roundtrip",
        )
        db.expire_all()
        db.refresh(position)
        close_order = db.execute(select(OrderRecord).where(
            OrderRecord.environment_mode == TARGET,
            OrderRecord.market_type == MARKET,
            OrderRecord.shadow.is_(False),
            OrderRecord.id != opened.id,
        ).order_by(OrderRecord.id.desc())).scalars().first()
        if (not close_result.get("ok") or not close_result.get("sent_to_exchange")
                or close_order is None or close_order.status != "filled"
                or position.status != "closed" or float(position.quantity or 0) > 1e-10):
            state = db.get(SystemState, 1)
            if state is not None:
                state.emergency_stop = True
                state.bot_run_state = "stopped"
                state.autonomous_enabled = False
                state.bot_stop_reason = "demo_roundtrip_close_not_confirmed"
                db.add(state)
                db.commit()
            abort("close_not_confirmed_no_retry",
                  close_result=close_result,
                  close_order_status=getattr(close_order, "status", None),
                  position_status=position.status,
                  remaining_quantity=position.quantity)

        # Independent exchange-side confirmation that the net position is flat.
        final_account = adapter.get_account()
        if not isinstance(final_account, dict) or final_account.get("error"):
            abort("final_exchange_account_read_failed")
        residual = [
            row for row in final_account.get("positions", [])
            if str(row.get("symbol", "")).upper() == SYMBOL
            and abs(float(row.get("positionAmt", 0) or 0)) > 1e-10
        ]
        if residual:
            state = db.get(SystemState, 1)
            if state is not None:
                state.emergency_stop = True
                state.bot_run_state = "stopped"
                state.autonomous_enabled = False
                state.bot_stop_reason = "demo_roundtrip_exchange_position_not_flat"
                db.add(state)
                db.commit()
            abort("exchange_position_not_flat_after_close", residual_positions=residual)

        final_orders = adapter.get_open_orders(SYMBOL)
        if not isinstance(final_orders, list) or final_orders:
            abort("open_orders_remain_after_roundtrip",
                  open_order_count=(len(final_orders) if isinstance(final_orders, list) else None))

        state = db.get(SystemState, 1)
        state.bot_run_state = "stopped"
        state.autonomous_enabled = False
        state.emergency_stop = False
        state.bot_stop_reason = "controlled_futures_demo_roundtrip_completed"
        db.add(state)
        db.commit()
        report = {
            "ok": True,
            "account_target": TARGET,
            "market": MARKET,
            "symbol": SYMBOL,
            "leverage": position.leverage,
            "entry_order_status": opened.status,
            "close_order_status": close_order.status,
            "entry_fill_quantity": opened.filled_quantity,
            "entry_average_price": opened.avg_fill_price,
            "close_fill_quantity": close_order.filled_quantity,
            "close_average_price": close_order.avg_fill_price,
            "estimated_initial_margin_usdt": round(margin, 4),
            "margin_cap_usdt": settings.max_futures_trade_margin,
            "realized_pnl_before_fees": round(float(position.realized_pnl or 0), 6),
            "fees_usdt": round(float(position.fees_total or 0), 6),
            "local_position_status": position.status,
            "exchange_position_flat": True,
            "open_orders_remaining": 0,
            "orders_submitted": 2,
            "live_trading_enabled": False,
            "withdrawals_or_transfers_called": False,
            "execution_path": "Atlas BinanceExecutionService + supervised worker sizing/open/close helpers",
        }
        print(json.dumps(report, sort_keys=True, default=str))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
