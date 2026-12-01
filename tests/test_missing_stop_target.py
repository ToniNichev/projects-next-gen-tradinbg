"""A saved position with no target or stop (NULL or 0 in the database).

Restored as 0, a missing target used to sell at the next hourly check ("the
price is at or above 0"), and a missing stop left real coins unprotected with
no alert.
"""

from datetime import datetime, timezone

import pytest

from app.core.state import TradingState
from database import LIVE_POSITION_TAG, initialize_database
from live_trader import TradingMode
from paper_trader import PaperTrader
from tests.test_live_trend_hold import PRICE, live_trader, trend_config
from tests.test_pot_strategies_page import real_setup

MISSING = [None, 0.0]


def saved(stop, target, tag, trailing=0.0):
    db = initialize_database("sqlite:///:memory:")
    db.add_position({
        "side": "long", "entry_price": PRICE, "entry_time": datetime.now(timezone.utc), "amount": 0.01,
        "stop_loss": stop, "take_profit": target, "trailing_stop": trailing, "highest_price": PRICE,
        "is_open": True, "strategy_name": tag,
    })
    return db


def restored_live(stop, target, trailing=0.0, config=None):
    trader, exchange = live_trader(config, db=saved(stop, target, LIVE_POSITION_TAG, trailing))
    assert trader.open_position is not None
    exchange._balance = {"USDT": {"free": 0.0, "total": 0.0}, "BTC": {"free": 0.01, "total": 0.01}}
    sells = []
    trader.execute_market_sell = lambda **k: sells.append(k["exit_reason"]) or object()
    return trader, sells


def restored_paper(stop, target):
    t = PaperTrader(initial_usdt=1000, fee_rate=0.0, slippage=0.0, use_trailing_stop=False,
                    db_manager=saved(stop, target, None), enable_database=True)
    assert t.open_position is not None
    t.base_balance = 0.01
    return t


def no_stop_alerts(sent):
    return [n for n in sent if "has no stop" in n[0]]


# ---------------------------------------------------------------- live exits

@pytest.mark.parametrize("target", MISSING)
@pytest.mark.parametrize("price", [PRICE, PRICE * 0.95, PRICE * 3])
def test_live_missing_target_never_sells(target, price):
    trader, sells = restored_live(PRICE * 0.9, target)
    assert trader.update_position(price) is None and sells == []


@pytest.mark.parametrize("target", MISSING)
def test_live_missing_target_still_stops_out(target):
    trader, sells = restored_live(PRICE * 0.9, target)
    trader.update_position(PRICE * 0.89)
    assert sells == ["stop_loss"]


def test_live_normal_exits_are_unchanged():
    for price, expected in ((PRICE, []), (PRICE * 1.1, ["take_profit"]), (PRICE * 0.9, ["stop_loss"])):
        trader, sells = restored_live(PRICE * 0.9, PRICE * 1.1)
        trader.update_position(price)
        assert sells == expected


# ---------------------------------------------------------- missing-stop alert

@pytest.mark.parametrize("stop", MISSING)
def test_missing_stop_alerts_once(stop, no_real_notifications):
    trader, sells = restored_live(stop, PRICE * 2)
    trader.sync_positions()  # a start restores it a second time
    alerts = no_stop_alerts(no_real_notifications)
    assert len(alerts) == 1 and alerts[0][2] == "critical"
    trader.exchange.create_order.assert_not_called()  # no made-up stop
    assert sells == []


@pytest.mark.parametrize("stop", [PRICE * 0.9, PRICE * 1e-6])  # real stop, Trend Hold's placeholder
def test_no_alert_for_a_saved_stop_or_trend_holds_placeholder(stop, no_real_notifications):
    restored_live(stop, PRICE * 100)
    assert no_stop_alerts(no_real_notifications) == []


@pytest.mark.parametrize("trailing_on,alerts", [(True, 0), (False, 1)])
def test_an_active_trailing_stop_counts_as_protection(trailing_on, alerts, no_real_notifications):
    config = trend_config()
    config.use_trailing_stop = trailing_on
    restored_live(None, PRICE * 2, trailing=PRICE * 0.975, config=config)
    assert len(no_stop_alerts(no_real_notifications)) == alerts


def test_dry_run_does_not_alert(no_real_notifications):
    trader, _ = restored_live(PRICE * 0.9, PRICE * 2)
    trader.mode = TradingMode.DRY_RUN
    trader.open_position.stop_loss = 0.0
    trader._alert_if_restored_without_stop(trader.open_position, 99)
    assert no_stop_alerts(no_real_notifications) == []


# --------------------------------------------------------------- paper exits

@pytest.mark.parametrize("target", MISSING)
def test_paper_missing_target_never_sells_but_still_stops_out(target):
    t = restored_paper(PRICE * 0.9, target)
    assert t.update_position(PRICE * 3) is None
    assert t.update_position_intrabar(PRICE, PRICE * 3, PRICE * 0.95, PRICE) is None
    assert t.update_position(PRICE * 0.89).exit_reason == "stop_loss"


def test_paper_normal_target_still_sells():
    assert restored_paper(PRICE * 0.9, PRICE * 1.1).update_position(PRICE * 1.1).exit_reason == "take_profit"
    assert restored_paper(PRICE * 0.9, PRICE * 1.1).update_position_intrabar(
        PRICE, PRICE * 1.1, PRICE * 0.95, PRICE).exit_reason == "take_profit"


# ------------------------------------------------------------------ dashboard

def test_dashboard_state_accepts_a_missing_stop_or_target():
    TradingState(position_open=True, position_side="long", stop_loss=0.0, take_profit=0.0)
    for bad in ({"stop_loss": -1.0}, {"take_profit": -1.0}):
        with pytest.raises(ValueError):
            TradingState(position_open=True, position_side="long", **bad)


@pytest.mark.parametrize("target,shown", [(0.0, None), (PRICE * 1.1, PRICE * 1.1), (PRICE * 100, None)])
def test_pot_summary_shows_no_target_as_none(target, shown):
    from types import SimpleNamespace
    _, _, pots, *_ = real_setup()
    pots.get("manual").trader.open_position = SimpleNamespace(
        entry_price=PRICE, amount=0.01, side="long", stop_loss=PRICE * 0.9, take_profit=target,
        trailing_stop=0.0, entry_time=datetime.now(timezone.utc).isoformat())
    row = next(r for r in pots.summary(PRICE)["pots"] if r["name"] == "manual")
    assert row["take_profit"] == (None if shown is None else pytest.approx(shown))
