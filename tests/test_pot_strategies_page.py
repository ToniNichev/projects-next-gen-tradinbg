"""Strategies page with money pots: each pot's rule and the settings it uses.

On 2026-11-04 the old page's switch showed RSI + Bollinger Bands as off while
the Intraday pot traded it every hour, and one Presets click could rewrite the
settings a pot trades real money with.
"""

import threading
from types import SimpleNamespace

import pytest

import auth as _auth_module  # noqa: F401  (import order, see test_manual_trade_api)
from config import BotConfig
from database import initialize_database
from pots import POT_INTRADAY, POT_TREND, build_pots
from strategies.constants import StrategyNames
from strategies.rsi_bb_strategy import RSIBollingerBandsStrategy
from strategies.strategy_manager import StrategyManager
from strategies.trend_hold_strategy import TrendHoldStrategy
from strategies.ema_crossover_strategy import EMACrossoverStrategy
from strategies.macd_volume_strategy import MACDVolumeStrategy
from app.api import pot_settings
from tests.test_pots import make_config


def real_setup():
    db = initialize_database("sqlite:///:memory:")
    config = make_config(dashboard_auth_enabled=False, enable_rate_limiting=False)
    cfgs = BotConfig.load().get_strategy_configs()
    rsi = RSIBollingerBandsStrategy(cfgs["rsi_bb"])
    trend = TrendHoldStrategy(cfgs["trend_hold"])
    sm = StrategyManager([trend, rsi, EMACrossoverStrategy(cfgs["ema_crossover"]),
                          MACDVolumeStrategy(cfgs["macd_volume"])])
    pots = build_pots(config, exchange=None, db_manager=db, strategy_manager=sm, trading_mode="paper")
    return db, config, pots, sm, rsi, trend


@pytest.fixture
def client():
    from app import create_app, init_services
    from auth import get_auth_config
    get_auth_config().enabled = False
    db, config, pots, sm, rsi, trend = real_setup()
    app = create_app()
    app.config.update(TESTING=True)
    state = init_services(pots.get(POT_TREND).trader, threading.Lock(), None, sm, config)
    state.set_pot_manager(pots)
    try:
        yield app.test_client(), db, pots, rsi, trend
    finally:
        state.set_pot_manager(None)


def test_each_pot_lists_only_the_settings_it_uses(client):
    c, *_ = client
    data = c.get("/api/pot-strategies").get_json()
    assert data["pots_enabled"] is True
    by = {p["name"]: p for p in data["pots"]}
    keys = {n: [f["key"] for f in p["settings"]] for n, p in by.items()}
    assert "strategy_rsi_bb_rsi_oversold" in keys["intraday"]
    assert keys["trend"] == ["strategy_trend_ma_days", "strategy_trend_band", "strategy_trend_emergency_stop_pct"]
    assert "take_profit_pct" in keys["manual"]
    # Percents shown as percents; shared settings name the other pot
    band = next(f for f in by["trend"]["settings"] if f["key"] == "strategy_trend_band")
    assert band["unit"] == "%" and band["value"] == pytest.approx(1.0)
    atr = next(f for f in by["intraday"]["settings"] if f["key"] == "atr_stop_multiplier")
    assert atr["also"] == ["Manual"]
    assert any("RSI (14 hours) below 30" in r for r in by["intraday"]["rules"])
    assert "Trend Hold" not in " ".join(data["unused_strategies"])


def test_check_only_saves_nothing(client):
    c, db, pots, rsi, _ = client
    r = c.post("/api/pot-strategies/update", json={"pot": "intraday",
               "changes": {"strategy_rsi_bb_rsi_oversold": 25}})
    j = r.get_json()
    assert r.status_code == 200 and j["applied"] is False
    assert j["changes"][0]["before"] == 30 and j["changes"][0]["after"] == 25
    assert rsi.rsi_oversold == 30
    assert "strategy_rsi_bb_rsi_oversold" not in db.get_all_strategy_configs()


def test_confirmed_change_reaches_the_running_strategy(client):
    c, db, pots, rsi, _ = client
    r = c.post("/api/pot-strategies/update", json={"pot": "intraday", "confirm": True,
               "changes": {"strategy_rsi_bb_rsi_oversold": 25, "strategy_rsi_bb_take_profit_pct": 2.5}})
    j = r.get_json()
    assert r.status_code == 200 and j["success"] and j["applied"] and not j["not_applied"]
    assert rsi.rsi_oversold == 25 and rsi.take_profit_pct == pytest.approx(0.025)
    assert pots.get(POT_INTRADAY).strategy is rsi
    assert db.get_all_strategy_configs()["strategy_rsi_bb_take_profit_pct"] == pytest.approx(0.025)


@pytest.mark.parametrize("pot,changes", [
    ("trend", {"strategy_rsi_bb_rsi_oversold": 25}),      # not this pot's setting
    ("intraday", {"strategy_rsi_bb_rsi_oversold": 99}),   # out of range
    ("intraday", {"rsi_period": 14.5}),                   # not whole
    ("intraday", {"use_atr_stops": "yes"}),               # not on/off
    ("intraday", {"strategy_rsi_bb_rsi_oversold": 30}),   # nothing changes
    ("nope", {"rsi_period": 10}),
])
def test_bad_changes_are_refused(client, pot, changes):
    c, db, *_ = client
    r = c.post("/api/pot-strategies/update", json={"pot": pot, "changes": changes, "confirm": True})
    assert r.status_code == 400
    assert not set(db.get_all_strategy_configs()) & pot_settings.LIVE_KEYS


def test_presets_are_off_and_old_form_skips_pot_settings(client):
    c, db, *_ = client
    r = c.post("/api/presets/anything/apply")
    assert r.status_code == 409
    r = c.post("/api/strategy-config/update", json={"strategy_rsi_bb_rsi_oversold": 10, "short_window": 9})
    j = r.get_json()
    assert j["skipped_pot_keys"] == ["strategy_rsi_bb_rsi_oversold"]
    saved = db.get_all_strategy_configs()
    assert "strategy_rsi_bb_rsi_oversold" not in saved and saved["short_window"] == 9


def test_strategies_page_is_the_pot_page(client):
    c, *_ = client
    assert b"Pot strategies" in c.get("/strategies").data
    old = c.get("/strategies/all").data
    assert b"Strategy Center" in old and b"Money pots are on" in old


def test_display_conversions():
    assert pot_settings.from_display("strategy_trend_band", 1.5) == pytest.approx(0.015)
    assert pot_settings.to_display("strategy_trend_band", 0.015) == pytest.approx(1.5)
    with pytest.raises(ValueError):
        pot_settings.from_display("strategy_trend_ma_days", 5)
    assert set(pot_settings.POT_FIELDS[StrategyNames.TREND_HOLD]) <= set(pot_settings.FIELDS)


def add(pots, name, strategy):
    pots.add_pot(name, strategy, source="test")
    return pots.get(name)


def test_ema_and_macd_pots_get_cards(client):
    c, db, pots, rsi, _ = client
    add(pots, "ema", "ema_crossover")
    macd = add(pots, "macd", "macd_volume")
    data = c.get("/api/pot-strategies").get_json()
    by = {p["name"]: p for p in data["pots"]}
    ema_keys = {f["key"]: f for f in by["ema"]["settings"]}
    assert "short_window" in ema_keys
    intraday_label = pots.get("intraday").label
    assert intraday_label in ema_keys["rsi_period"]["also"]  # RSI length is shared
    assert any("crossed above" in r for r in by["ema"]["rules"])
    m = {f["key"]: f for f in by["macd"]["settings"]}
    # MACD keeps the shared volume switch under another name
    assert m["require_volume_confirmation"]["value"] == bool(macd.strategy.use_volume_filter)
    assert any("MACD" in r for r in by["macd"]["rules"])
    # Backtest runs only this pot's strategy
    assert by["macd"]["backtest"]["strategy_macd_enabled"] is True
    assert not any(v for k, v in by["macd"]["backtest"].items() if k != "strategy_macd_enabled")
    assert by["manual"]["backtest"] is None
    # Add-a-pot choices say where a strategy already runs
    ch = {x["key"]: x for x in data["strategy_choices"]}
    assert ch["rsi_bb"]["blurb"] and ch["rsi_bb"]["running_in"] == [intraday_label]
    assert ch["trend_hold"]["running_in"] == [pots.get("trend").label]


def test_fast_average_must_stay_shorter(client):
    c, db, pots, *_ = client
    ema = add(pots, "ema", "ema_crossover")
    r = c.post("/api/pot-strategies/update", json={"pot": "ema", "confirm": True,
               "changes": {"short_window": ema.strategy.long_window}})
    assert r.status_code == 400 and "less than" in r.get_json()["error"]


def test_macd_change_reaches_the_strategy(client):
    c, db, pots, *_ = client
    macd = add(pots, "macd", "macd_volume")
    r = c.post("/api/pot-strategies/update", json={"pot": "macd", "confirm": True,
               "changes": {"strategy_macd_take_profit_pct": 6, "require_volume_confirmation": False}})
    j = r.get_json()
    assert j["success"], j
    assert macd.strategy.take_profit_pct == pytest.approx(0.06) and macd.strategy.use_volume_filter is False


def test_pages_link_to_the_add_form(client):
    c, *_ = client
    assert b'id="ps-add"' in c.get("/strategies").data


def test_old_form_protects_a_setting_once_a_pot_uses_it(client):
    c, db, pots, *_ = client
    r = c.post("/api/strategy-config/update", json={"short_window": 9})
    assert r.get_json()["skipped_pot_keys"] == []
    add(pots, "ema", "ema_crossover")
    r = c.post("/api/strategy-config/update", json={"short_window": 7})
    assert r.get_json()["skipped_pot_keys"] == ["short_window"]
    assert db.get_all_strategy_configs()["short_window"] == 9


def test_every_setting_has_a_longer_explanation(client):
    """2026-11-16: each setting gets a "More" box with detail and an example."""
    assert all(pot_settings.more_of(k) for k in pot_settings.FIELDS)
    c, *_ = client
    data = c.get("/api/pot-strategies").get_json()
    for pot in data["pots"]:
        for f in pot["settings"]:
            assert f["more"] and all(isinstance(t, str) and t for t in f["more"]), f["key"]
    # Shared text (the RSI+BB stop uses the general stop's explanation)
    assert pot_settings.more_of("strategy_rsi_bb_stop_loss_pct") == pot_settings.more_of("stop_loss_pct")


# --- the text for BTC a pot holds comes from the position, not the settings ---

def held(stop, target, entry=100000.0, **extra):
    return SimpleNamespace(entry_price=entry, stop_loss=stop, take_profit=target,
                           trailing_stop=0.0, amount=0.01, side="long", **extra)


def rules_of(c, name):
    r = c.get("/api/pot-strategies")
    assert r.status_code == 200, r.get_json()
    return " ".join(next(p for p in r.get_json()["pots"] if p["name"] == name)["rules"])


def give_signal(monkeypatch, pot, price=100000.0, **indicators):
    """A last signal with these indicators, and the same live price."""
    from app.api import strategies as api
    monkeypatch.setattr(api, "_current_price", lambda: price)
    pot.last_signal = SimpleNamespace(price=price, indicators=indicators, info={})


def test_trend_stop_is_the_one_saved_at_the_buy(client):
    c, db, pots, rsi, trend = client
    trend.emergency_stop_pct = 0.05  # changed after the buy
    pots.get(POT_TREND).trader.open_position = held(90000.0, 1e7)
    text = rules_of(c, "trend")
    assert "its stop is $90,000" in text
    assert "$95,000" not in text
    assert "For the next buy: emergency stop 5% below" in text


def test_trend_bought_without_a_stop_is_not_shown_as_protected(client):
    c, db, pots, rsi, trend = client
    trend.emergency_stop_pct = 0.05
    pots.get(POT_TREND).trader.open_position = held(0.1, 1e7)  # Trend Hold's "no stop" placeholder
    text = rules_of(c, "trend")
    assert "it has no stop" in text and "$95,000" not in text


def test_trend_stop_stays_shown_after_the_setting_is_turned_off(client):
    c, db, pots, rsi, trend = client
    trend.emergency_stop_pct = 0.0
    pots.get(POT_TREND).trader.open_position = held(90000.0, 1e7)
    text = rules_of(c, "trend")
    assert "its stop is $90,000" in text and "No stop:" not in text


def test_trend_in_cash_describes_the_setting(client):
    c, db, pots, rsi, trend = client
    trend.emergency_stop_pct = 0.0
    assert "No stop:" in rules_of(c, "trend")
    trend.emergency_stop_pct = 0.05
    text = rules_of(c, "trend")
    assert "Emergency stop 5% below" in text and "the moment" not in text


def test_trend_is_checked_every_hour(client):
    text = rules_of(client[0], "trend")
    assert "Every hour" in text and "Once a day" not in text


@pytest.mark.parametrize("name", ["trend", "intraday", "manual"])
@pytest.mark.parametrize("missing", [None, 0.0])
def test_missing_stop_and_target_dont_break_the_page(client, name, missing):
    c, db, pots, *_ = client
    pots.get(name).trader.open_position = held(missing, missing)
    text = rules_of(c, name)
    assert "it has no stop" in text and "$0" not in text
    if name != "trend":
        assert "it has no profit target" in text


def test_intraday_held_levels_ignore_later_setting_changes(client):
    c, db, pots, rsi, _ = client
    pots.get(POT_INTRADAY).trader.open_position = held(98000.0, 101000.0)
    rsi.take_profit_pct, rsi.stop_loss_pct, rsi.use_atr_stops = 0.07, 0.09, False
    text = rules_of(c, "intraday")
    assert "its target is $101,000 (checked every hour" in text and "its stop is $98,000" in text
    assert "7%" not in text and "9% below" not in text


def test_manual_held_levels_come_from_the_position(client):
    c, db, pots, *_ = client
    pots.get("manual").trader.open_position = held(95500.0, 104500.0)
    text = rules_of(c, "manual")
    assert "its stop is $95,500" in text and "its target is $104,500" in text


def test_says_whether_a_stop_order_waits_on_the_exchange(client):
    c, db, pots, *_ = client
    trader = pots.get(POT_INTRADAY).trader
    trader.open_position = held(98000.0, 101000.0, exchange_stop_order_id="123")
    assert "a stop-limit order waiting on Binance.US" in rules_of(c, "intraday")
    trader.open_position = held(98000.0, 101000.0, exchange_stop_order_id=None)
    assert "no stop order on the exchange" in rules_of(c, "intraday")


def test_trailing_stop_counts_only_when_it_is_on(client):
    c, db, pots, *_ = client
    trader = pots.get(POT_INTRADAY).trader
    trader.open_position = held(98000.0, 105000.0)
    trader.open_position.trailing_stop = 99500.0
    trader.use_trailing_stop = False
    assert "its stop is $98,000" in rules_of(c, "intraday")
    trader.use_trailing_stop = True
    assert "its stop is $99,500" in rules_of(c, "intraday")


def test_live_trader_trailing_setting_is_read_from_its_config():
    pos = held(98000.0, 105000.0)
    pos.trailing_stop = 99500.0
    for on, expected in ((False, 98000.0), (True, 99500.0)):
        trader = SimpleNamespace(config=SimpleNamespace(use_trailing_stop=on))
        assert pot_settings._held_stop(pos, trader) == expected


def test_example_buy_matches_the_strategy_and_is_left_out_above_the_middle_band(client, monkeypatch):
    c, db, pots, rsi, _ = client
    rsi.use_atr_stops, rsi.take_profit_pct, rsi.stop_loss_pct = False, 0.03, 0.02
    pot = pots.get(POT_INTRADAY)
    bands = dict(rsi=40.0, bb_lower=97000.0, bb_upper=105000.0)
    give_signal(monkeypatch, pot, bb_middle=101000.0, **bands)
    assert "would aim for $101,000 and stop at $98,000" in rules_of(c, "intraday")
    give_signal(monkeypatch, pot, bb_middle=106000.0, **bands)
    assert "would aim for $103,000" in rules_of(c, "intraday")
    give_signal(monkeypatch, pot, bb_middle=99000.0, **bands)
    assert "would aim for" not in rules_of(c, "intraday")
