"""Manual buys you confirm in the dashboard skip the per-trade dollar limits
(BOT_MAX_SINGLE_TRADE_USD and the confirmation threshold). Those exist to
stop an unattended strategy from sizing a buy wrong; the Manual pot only
spends cash you moved into it. Automatic pots keep both limits.

On 2026-12-04 five Max buys of about $133 from the Manual pot were refused by
the $120 cap with only "see server logs" on the dashboard."""

import os

os.environ.setdefault("DASHBOARD_AUTH_ENABLED", "false")

import threading
from datetime import datetime, timezone

import pytest

import auth as _auth_module  # noqa: F401  (import order)
from live_trader import LiveTrader, TradingMode
from strategies.base_strategy import StrategySignal
from tests.test_live_trader import MockExchange, create_test_config


def signal(manual=True, source="dashboard"):
    info = {"manual_trade": True, "source": source} if manual else {"strategy": "x"}
    return StrategySignal(direction="bullish", price=50_000.0, confidence=1.0,
                          timestamp=datetime.now(timezone.utc), strategy_name="Manual",
                          stop_loss=48_000.0, take_profit=52_000.0, position_size=0.99,
                          indicators={}, info=info)


def trader(pot="live-manual", cap=120.0, confirm=True):
    cfg = create_test_config()
    cfg.max_single_trade_usd = cap
    cfg.require_trade_confirmation = confirm
    cfg.confirmation_threshold_usd = cap
    t = LiveTrader(MockExchange(), cfg, mode=TradingMode.PAPER)
    t.usdt_balance = 1_000.0
    t.base_balance = 0.0
    t.pot = pot
    return t


def test_strategy_buys_keep_the_cap():
    t = trader()
    ok, msg = t.validate_trade("buy", 0.003, 50_000.0)          # $150
    assert not ok and "max single-trade cap" in msg


def test_manual_buy_skips_both_limits_but_not_the_others():
    t = trader()
    assert t.validate_trade("buy", 0.003, 50_000.0, is_manual=True)[0]
    # Exchange minimums still apply
    ok, msg = t.validate_trade("buy", 0.00001, 50_000.0, is_manual=True)
    assert not ok
    # So does the daily trade limit
    t.daily_trades = t.config.max_trades_per_day
    ok, msg = t.validate_trade("buy", 0.003, 50_000.0, is_manual=True)
    assert not ok and "Daily trade limit" in msg


@pytest.mark.parametrize("pot,sig,expected", [
    ("live-manual", signal(), True),
    ("manual", signal(), True),                               # paper pot tag
    ("live-manual", signal(manual=False), False),             # a strategy signal
    ("live-manual", signal(source="telegram"), False),        # not the dashboard
    ("live-trend", signal(), False),                          # another pot
    ("live-manual_x", signal(), False),                       # a pot named like it
    ("live-manual", None, False),
])
def test_only_dashboard_buys_on_the_manual_pot_count(pot, sig, expected):
    assert trader(pot=pot)._is_manual_buy(sig) is expected


def test_buy_over_120_goes_through_for_manual_only():
    t = trader()
    assert t.execute_market_buy(0.003, signal()) is not None   # about $150
    other = trader(pot="live-trend")
    assert other.execute_market_buy(0.003, signal()) is None
    assert "max single-trade cap" in other.last_refusal


def test_dashboard_shows_the_reason_a_buy_was_refused():
    from app import create_app, init_services
    from auth import get_auth_config
    get_auth_config().enabled = False
    t = trader(pot="")                  # no Manual pot: the limit applies
    app = create_app()
    app.config.update(TESTING=True, RATELIMIT_ENABLED=False)

    class Ex:
        def fetch_ticker(self, symbol):
            return {"last": 50_000.0, "bid": 49_999.0, "ask": 50_001.0}
    init_services(t, threading.Lock(), Ex(), None, t.config)
    r = app.test_client().post("/api/manual/buy", json={"position_size": 0.30})   # about $300
    j = r.get_json()
    assert r.status_code == 400
    assert j["error"].startswith("Not bought:") and "max single-trade cap" in j["error"]
    s = app.test_client().get("/api/manual/status").get_json()
    assert s["trade_cap_usd"] == 120.0 and s["manual_no_cap"] is False
