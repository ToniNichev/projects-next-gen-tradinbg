"""Signal alerts: a pot that can't trade its own signal (no money or paused)
messages its buy/sell signals when the checkbox is on. Pots that trade their
own money stay quiet (their trade messages cover it). Never trades."""
import os

os.environ.setdefault("DASHBOARD_AUTH_ENABLED", "false")

import pytest

from database import initialize_database
from pots import POT_INTRADAY, POT_MANUAL, POT_TREND, PotActionError
from tests.test_pots import build, candle, make_config


def setup(trend_usd=0.0, intraday_usd=15.0):
    db = initialize_database("sqlite:///:memory:")
    sent = []
    pots, trend, intraday, sm = build(
        db, config=make_config(pot_trend_usd=trend_usd, pot_intraday_usd=intraday_usd),
        notify=lambda t, b, severity: sent.append((t, b, severity)))
    return db, pots, trend, intraday, sm, sent


def test_off_by_default_nothing_sent():
    _, pots, trend, _, sm, sent = setup()
    trend.direction = "bullish"
    candle(pots, sm)
    assert not pots.get(POT_TREND).signal_alerts and sent == []


def test_empty_pot_messages_a_new_signal_once_and_never_trades():
    _, pots, trend, _, sm, sent = setup(trend_usd=0.0)
    pots.set_signal_alerts(POT_TREND, True)
    trend.direction = "bullish"
    r = candle(pots, sm)
    assert r[POT_TREND]["trade"] is None and not pots.get(POT_TREND).holding
    assert len(sent) == 1 and "BUY" in sent[0][0] and sent[0][2] == "info"
    assert "no money" in sent[0][1]
    candle(pots, sm)                      # same signal next hour: no repeat
    assert len(sent) == 1
    trend.direction = "neutral"; candle(pots, sm)
    trend.direction = "bearish"; candle(pots, sm)
    assert len(sent) == 2 and "SELL" in sent[1][0]
    trend.direction = "neutral"; candle(pots, sm)
    trend.direction = "bullish"; candle(pots, sm)   # a new buy signal after a pause in signals
    assert len(sent) == 3


def test_pot_with_money_stays_quiet_and_trades_as_usual():
    _, pots, _, intraday, sm, sent = setup(intraday_usd=15.0)
    pots.set_signal_alerts(POT_INTRADAY, True)
    assert not pots.advice_only(pots.get(POT_INTRADAY))
    intraday.direction = "bullish"
    r = candle(pots, sm)
    assert r[POT_INTRADAY]["trade"] is not None          # it bought with its own money
    assert not any("signal" in t for t, *_ in sent)


def test_paused_pot_with_money_messages_instead_of_buying():
    _, pots, _, intraday, sm, sent = setup(intraday_usd=15.0)
    pots.set_paused(POT_INTRADAY, True)
    pots.set_signal_alerts(POT_INTRADAY, True)
    intraday.direction = "bullish"
    r = candle(pots, sm)
    assert r[POT_INTRADAY]["trade"] is None
    assert len(sent) == 1 and "paused" in sent[0][1]


def test_setting_and_last_signal_survive_a_restart():
    db, pots, trend, _, sm, sent = setup(trend_usd=0.0)
    pots.set_signal_alerts(POT_TREND, True)
    trend.direction = "bearish"
    candle(pots, sm)
    assert len(sent) == 1
    sent2 = []
    pots2, trend2, _, sm2 = build(db, config=make_config(pot_trend_usd=0.0),
                                  notify=lambda t, b, severity: sent2.append(t))
    assert pots2.get(POT_TREND).signal_alerts
    trend2.direction = "bearish"
    candle(pots2, sm2)
    assert sent2 == []                    # already reported before the restart


def test_turning_on_reports_where_it_stands_now():
    _, pots, trend, _, sm, sent = setup(trend_usd=0.0)
    trend.direction = "bearish"
    candle(pots, sm)                      # alerts off: nothing
    pots.set_signal_alerts(POT_TREND, True)
    candle(pots, sm)
    assert len(sent) == 1 and "SELL" in sent[0][0]


def test_manual_pot_has_no_signals():
    _, pots, *_ = setup()
    with pytest.raises(PotActionError):
        pots.set_signal_alerts(POT_MANUAL, True)


def test_a_failing_notifier_never_stops_the_hourly_check():
    db = initialize_database("sqlite:///:memory:")

    def boom(*a, **k):
        raise RuntimeError("push service down")
    pots, trend, _, sm = build(db, config=make_config(pot_trend_usd=0.0), notify=boom)
    pots.set_signal_alerts(POT_TREND, True)
    trend.direction = "bullish"
    r = candle(pots, sm)
    assert r[POT_TREND]["note"] is None or "couldn't trade" not in r[POT_TREND]["note"]


def test_summary_shows_the_switch():
    _, pots, *_ = setup(trend_usd=0.0)
    pots.set_signal_alerts(POT_TREND, True)
    row = next(r for r in pots.summary(77_000.0)["pots"] if r["name"] == POT_TREND)
    assert row["signal_alerts"] is True and row["advice_only"] is True
