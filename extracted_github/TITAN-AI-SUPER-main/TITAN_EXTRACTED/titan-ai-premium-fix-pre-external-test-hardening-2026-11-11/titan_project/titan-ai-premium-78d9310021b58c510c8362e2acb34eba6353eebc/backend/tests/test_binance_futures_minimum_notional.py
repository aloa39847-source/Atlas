from app.services.binance_trading_worker import _required_futures_leverage_for_minimum_notional


def test_required_leverage_is_the_minimum_needed_for_exchange_notional_under_margin_cap():
    assert _required_futures_leverage_for_minimum_notional(50.0, 30.0, 10.0) == 2
    assert _required_futures_leverage_for_minimum_notional(100.0, 30.0, 10.0) == 4
    assert _required_futures_leverage_for_minimum_notional(300.0, 30.0, 10.0) == 10


def test_required_leverage_fails_closed_when_exchange_minimum_exceeds_max_margin_and_leverage():
    assert _required_futures_leverage_for_minimum_notional(301.0, 30.0, 10.0) is None
    assert _required_futures_leverage_for_minimum_notional(50.0, 0.0, 10.0) is None
    assert _required_futures_leverage_for_minimum_notional(50.0, 30.0, 0.5) is None


def test_no_exchange_minimum_keeps_default_one_x_leverage():
    assert _required_futures_leverage_for_minimum_notional(0.0, 30.0, 10.0) == 1
