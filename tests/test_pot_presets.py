"""Presets per pot on the Strategies page: tested defaults, your saved
settings, and undo of the last applied change. A preset only fills the form;
applying goes through the same check + confirm as a change typed by hand."""

import pytest

from app.api import pot_settings
from strategies.constants import StrategyNames
from tests.test_pot_strategies_page import client  # noqa: F401  (fixture)


def pot_of(c, name):
    return next(p for p in c.get("/api/pot-strategies").get_json()["pots"] if p["name"] == name)


def apply(c, pot, changes):
    r = c.post("/api/pot-strategies/update", json={"pot": pot, "changes": changes, "confirm": True})
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def test_tested_defaults_cover_every_setting_and_are_valid():
    for key, fields in pot_settings.POT_FIELDS.items():
        vals = pot_settings.default_values(key)
        assert set(vals) == set(fields), key
        for k, v in vals.items():
            assert pot_settings.to_display(k, pot_settings.from_display(k, v)) == v
    trend = pot_settings.default_values(StrategyNames.TREND_HOLD)
    assert trend == {"strategy_trend_ma_days": 100, "strategy_trend_band": 1.0,
                     "strategy_trend_emergency_stop_pct": 0.0}
    rsi = pot_settings.default_values(StrategyNames.RSI_BB_MEAN_REVERSION)
    assert rsi["strategy_rsi_bb_trend_filter_days"] == 100     # the backtested filter


def test_page_lists_presets_and_nothing_saved_at_first(client):  # noqa: F811
    c, *_ = client
    p = pot_of(c, "trend")
    assert p["presets"]["defaults"]["values"]["strategy_trend_ma_days"] == 100
    assert "tested rule" in p["presets"]["defaults"]["note"]
    assert p["presets"]["saved"] is None and p["presets"]["undo"] is None


def test_applying_a_change_keeps_what_it_replaced_for_undo(client):  # noqa: F811
    c, _, _, _, trend = client
    apply(c, "trend", {"strategy_trend_band": 2.5})
    assert trend.band == pytest.approx(0.025)
    undo = pot_of(c, "trend")["presets"]["undo"]
    assert undo["values"] == {"strategy_trend_band": 1.0}
    # Undo is an ordinary change: check, confirm, and it can be undone again
    apply(c, "trend", undo["values"])
    assert trend.band == pytest.approx(0.01)
    assert pot_of(c, "trend")["presets"]["undo"]["values"] == {"strategy_trend_band": 2.5}


def test_save_mine_keeps_the_settings_in_use_and_changes_nothing(client):  # noqa: F811
    c, _, _, rsi, _ = client
    apply(c, "intraday", {"strategy_rsi_bb_rsi_oversold": 25})
    r = c.post("/api/pot-strategies/preset", json={"pot": "intraday", "action": "save"})
    assert r.status_code == 200 and r.get_json()["success"]
    saved = pot_of(c, "intraday")["presets"]["saved"]
    assert saved["values"]["strategy_rsi_bb_rsi_oversold"] == 25
    assert rsi.rsi_oversold == 25
    # Change it, then load "mine" back the normal way
    apply(c, "intraday", {"strategy_rsi_bb_rsi_oversold": 32})
    plan = c.post("/api/pot-strategies/update", json={"pot": "intraday", "changes": saved["values"]}).get_json()
    assert plan["applied"] is False
    assert [(x["key"], x["after"]) for x in plan["changes"]] == [("strategy_rsi_bb_rsi_oversold", 25)]
    assert rsi.rsi_oversold == 32                         # nothing applied without confirm
    r = c.post("/api/pot-strategies/preset", json={"pot": "intraday", "action": "forget"})
    assert r.status_code == 200 and pot_of(c, "intraday")["presets"]["saved"] is None
    r = c.post("/api/pot-strategies/preset", json={"pot": "intraday", "action": "forget"})
    assert r.status_code == 404


def test_saved_settings_are_per_pot(client):  # noqa: F811
    c, *_ = client
    c.post("/api/pot-strategies/preset", json={"pot": "trend", "action": "save"})
    assert pot_of(c, "trend")["presets"]["saved"] is not None
    assert pot_of(c, "intraday")["presets"]["saved"] is None


def test_bad_requests(client):  # noqa: F811
    c, *_ = client
    assert c.post("/api/pot-strategies/preset", json={"pot": "nope", "action": "save"}).status_code == 400
    assert c.post("/api/pot-strategies/preset", json={"pot": "trend", "action": "wipe"}).status_code == 400


def test_old_presets_page_doesnt_list_pot_presets(client):  # noqa: F811
    c, *_ = client
    c.post("/api/pot-strategies/preset", json={"pot": "trend", "action": "save"})
    apply(c, "trend", {"strategy_trend_band": 2.0})
    names = [p["name"] for p in c.get("/api/presets").get_json()["presets"]]
    assert not any(n.startswith("_pot_") for n in names)


def test_a_stale_saved_setting_is_dropped(client):  # noqa: F811
    c, db, *_ = client
    db.save_preset("_pot_saved_trend", "x", "", {"strategy_trend_ma_days": 150, "gone_setting": 3,
                                                  "strategy_trend_band": 999}, category="pot_saved")
    assert pot_of(c, "trend")["presets"]["saved"]["values"] == {"strategy_trend_ma_days": 150}
