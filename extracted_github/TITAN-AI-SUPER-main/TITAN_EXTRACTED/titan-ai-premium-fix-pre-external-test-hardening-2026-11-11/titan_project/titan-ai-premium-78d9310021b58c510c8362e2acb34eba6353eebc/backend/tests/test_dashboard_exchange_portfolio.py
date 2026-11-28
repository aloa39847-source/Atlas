from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import star_app
from app.models import db as dbmod
from app.models.entities import PositionRecord, SystemState
from app.services.binance_trading_worker import _manage_positions
from app.services.demo_worker_supervisor import demo_worker_supervisor


def _db(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'dashboard-portfolio.db'}",
        connect_args={"check_same_thread": False},
        future=True,
    )
    dbmod.Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)
    return engine, factory()


def _position(db, *, environment="testnet", market="futures", shadow=False, metadata=None):
    position = PositionRecord(
        environment_mode=environment,
        market_type=market,
        symbol="BTCUSDT",
        side="long" if market == "futures" else "long_spot",
        quantity=0.001,
        entry_avg_price=60000.0,
        mark_price=61000.0,
        unrealized_pnl=1.0,
        realized_pnl=0.0,
        fees_total=0.0,
        leverage=2.0 if market == "futures" else 1.0,
        status="open",
        shadow=shadow,
        metadata_json=metadata or {},
    )
    db.add(position)
    db.commit()
    return position


def test_external_futures_portfolio_uses_signed_exchange_account_not_shadow_cash(tmp_path, monkeypatch):
    engine, db = _db(tmp_path)
    position = _position(db)
    monkeypatch.setattr(star_app, "db_sess", lambda: db)
    monkeypatch.setattr(star_app, "require_user", lambda request, session: (SimpleNamespace(id=7), None))
    monkeypatch.setattr(star_app.core_service, "get_state", lambda session: {
        "account_target": "testnet", "market_type": "futures",
    })
    account = {
        "canTrade": True,
        "availableBalance": "100.00",
        "totalMarginBalance": "105.00",
        "totalWalletBalance": "100.00",
        "totalUnrealizedProfit": "5.00",
        "positions": [{
            "symbol": "BTCUSDT", "positionAmt": "0.001",
            "entryPrice": "60000", "markPrice": "61000",
            "unrealizedProfit": "1", "leverage": "2", "positionSide": "BOTH",
        }],
    }
    monkeypatch.setattr(star_app, "_get_binance_adapter", lambda market: SimpleNamespace(get_account=lambda: account))

    try:
        response = asyncio.run(star_app.portfolio(SimpleNamespace(query_params={
            "environment_mode": "testnet", "market_type": "futures",
        })))
        payload = json.loads(response.body.decode("utf-8"))
        assert response.status_code == 200
        assert payload["snapshot"]["cash_balance"] == 100.0
        assert payload["snapshot"]["equity_estimate"] == 105.0
        assert payload["snapshot"]["cash_balance"] != 500.0
        assert len(payload["positions"]) == 1
        assert payload["positions"][0]["id"] == position.id
        assert payload["positions"][0]["exchange_verified"] is True
        assert payload["positions"][0]["can_request_close"] is True
        assert payload["account_sync"]["ok"] is True
    finally:
        db.close()
        engine.dispose()


def test_external_position_close_request_queues_for_matching_supervised_worker_only(monkeypatch):
    position = SimpleNamespace(
        id=41, status="open", quantity=0.001, shadow=False,
        environment_mode="testnet", market_type="spot", metadata_json={},
        symbol="BTCUSDT",
    )

    class FakeDB:
        def get(self, model, position_id):
            assert position_id == 41
            return position

        def add(self, value):
            pass

        def commit(self):
            pass

        def close(self):
            pass

    db = FakeDB()
    monkeypatch.setattr(star_app, "db_sess", lambda: db)
    monkeypatch.setattr(star_app, "require_user", lambda request, session: (SimpleNamespace(id=9), None))
    monkeypatch.setattr(star_app.core_service, "get_state", lambda session: {
        "account_target": "testnet", "market_type": "spot",
        "bot_run_state": "running", "emergency_stop": False,
    })
    monkeypatch.setattr(demo_worker_supervisor, "status", lambda: {
        "running": True, "account_target": "testnet", "market_type": "spot",
    })

    response = asyncio.run(star_app.position_close_request(SimpleNamespace(
        path_params={"position_id": "41"},
    )))
    payload = json.loads(response.body.decode("utf-8"))

    assert response.status_code == 202
    assert payload["queued"] is True
    assert position.metadata_json["manual_close_requested"] is True
    assert position.metadata_json["manual_close_requested_by"] == 9


def test_live_position_close_requires_fresh_live_approval(monkeypatch):
    position = SimpleNamespace(
        id=42, status="open", quantity=0.001, shadow=False,
        environment_mode="live", market_type="futures", metadata_json={},
        symbol="BTCUSDT",
    )

    class FakeDB:
        def get(self, model, position_id):
            return position

        def add(self, value):
            pass

        def commit(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(star_app, "db_sess", lambda: FakeDB())
    monkeypatch.setattr(star_app, "require_user", lambda request, session: (SimpleNamespace(id=9), None))
    monkeypatch.setattr(star_app.core_service, "get_state", lambda session: {
        "account_target": "live", "market_type": "futures",
        "bot_run_state": "running", "emergency_stop": False,
        "live_trading_enabled": False, "live_confirmed_by_user": False,
    })
    monkeypatch.setattr(demo_worker_supervisor, "status", lambda: {
        "running": True, "account_target": "live", "market_type": "futures",
    })

    response = asyncio.run(star_app.position_close_request(SimpleNamespace(
        path_params={"position_id": "42"},
    )))
    payload = json.loads(response.body.decode("utf-8"))

    assert response.status_code == 409
    assert payload["error"] == "live_execution_not_explicitly_approved"
    assert "manual_close_requested" not in position.metadata_json


def test_worker_processes_manual_close_request_through_supervised_close_path(tmp_path, monkeypatch):
    engine, db = _db(tmp_path)
    position = _position(
        db, environment="testnet", market="spot", shadow=False,
        metadata={"manual_close_requested": True, "stop_loss": 59000, "take_profit": 62000},
    )
    calls = []
    adapter = SimpleNamespace(_market_price=lambda symbol: 61000.0)
    monkeypatch.setattr("app.services.binance_trading_worker._read_control", lambda: {
        "emergency_stop": False, "bot_run_state": "running",
    })
    monkeypatch.setattr("app.services.binance_trading_worker._has_pending", lambda *args, **kwargs: False)
    monkeypatch.setattr(
        "app.services.binance_trading_worker._close_position",
        lambda *args, **kwargs: calls.append(kwargs.get("exit_reason")),
    )

    try:
        _manage_positions(db, adapter, {}, "testnet", "spot")
        assert calls == ["manual_close"]
        assert position.status == "open"
        assert position.metadata_json["manual_close_requested"] is True
    finally:
        db.close()
        engine.dispose()
