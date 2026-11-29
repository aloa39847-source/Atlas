from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.entities import Base, DailyRiskSnapshot, PositionRecord
from app.services.binance_trading_worker import _daily_loss_exceeded


def test_daily_loss_counts_realized_loss_from_partially_closed_open_position():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        session.add(PositionRecord(
            environment_mode="testnet",
            market_type="futures",
            symbol="BTCUSDT",
            side="long",
            quantity=0.01,
            entry_avg_price=100000.0,
            mark_price=96500.0,
            leverage=2.0,
            realized_pnl=-40.0,
            unrealized_pnl=-35.0,
            status="open",
            shadow=False,
        ))
        session.commit()

        # 7% of $1,000 is $70. The open position has $40 realized loss
        # from a partial close plus $35 unrealized loss: $75 total.
        assert _daily_loss_exceeded(
            session, "testnet", "futures", 1000.0,
            {"max_daily_loss_cap": 0.07},
        ) is True
    finally:
        session.close()
        Base.metadata.drop_all(engine)
        engine.dispose()



def test_daily_loss_uses_persisted_start_of_day_equity_for_futures():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        limits = {"max_daily_loss_cap": 0.07}
        assert _daily_loss_exceeded(session, "testnet", "futures", 1000.0, limits) is False
        snapshot = session.query(DailyRiskSnapshot).one()
        assert snapshot.baseline_equity == 1000.0

        # The baseline must not be recalculated down after losses occur.
        assert _daily_loss_exceeded(session, "testnet", "futures", 920.0, limits) is True
        assert session.query(DailyRiskSnapshot).one().baseline_equity == 1000.0
    finally:
        session.close()
        Base.metadata.drop_all(engine)
        engine.dispose()


def test_prior_day_partial_realized_loss_is_not_charged_to_today():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        session.add(PositionRecord(
            environment_mode="testnet",
            market_type="futures",
            symbol="BTCUSDT",
            side="long",
            quantity=0.01,
            entry_avg_price=100000.0,
            mark_price=100000.0,
            leverage=2.0,
            realized_pnl=-500.0,
            unrealized_pnl=0.0,
            status="open",
            shadow=False,
            metadata_json={
                "daily_realized_pnl_date": "2000-01-01",
                "daily_realized_pnl": -500.0,
            },
        ))
        session.commit()

        assert _daily_loss_exceeded(
            session, "testnet", "futures", 1000.0,
            {"max_daily_loss_cap": 0.07},
        ) is False
    finally:
        session.close()
        Base.metadata.drop_all(engine)
        engine.dispose()
