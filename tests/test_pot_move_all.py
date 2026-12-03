"""Move money: amount "all" moves exactly all of a pot's cash (leaving $0),
never its BTC, and refuses when there's nothing to move."""
import os

os.environ.setdefault("DASHBOARD_AUTH_ENABLED", "false")

import pytest

from database import initialize_database
from pots import POT_INTRADAY, POT_MANUAL, POT_TREND, UNASSIGNED, TransferError
from tests.test_pots import build, candle, make_config


def setup():
    db = initialize_database("sqlite:///:memory:")
    pots, trend, intraday, sm = build(db, config=make_config(pot_intraday_usd=12.38071709))
    return db, pots, trend, intraday, sm


def test_all_moves_the_exact_cash_and_leaves_zero():
    db, pots, *_ = setup()
    before = pots.get(POT_MANUAL).balances()["USDT"]
    r = pots.transfer(POT_INTRADAY, POT_MANUAL, "all")
    assert pots.get(POT_INTRADAY).balances()["USDT"] == pytest.approx(0.0, abs=1e-9)
    assert pots.get(POT_MANUAL).balances()["USDT"] == pytest.approx(before + 12.38071709)
    assert "$12.38" in r["message"]
    # the record survives a restart: same balances after rebuilding from the db
    pots2, *_ = build(db, config=make_config(pot_intraday_usd=12.38071709))
    assert pots2.get(POT_INTRADAY).balances()["USDT"] == pytest.approx(0.0, abs=1e-9)


def test_all_with_any_capitalisation():
    _, pots, *_ = setup()
    pots.transfer(POT_INTRADAY, POT_MANUAL, " ALL ")
    assert pots.get(POT_INTRADAY).balances()["USDT"] == pytest.approx(0.0, abs=1e-9)


def test_all_from_an_empty_pot_is_refused():
    _, pots, *_ = setup()
    pots.transfer(POT_INTRADAY, POT_MANUAL, "all")
    with pytest.raises(TransferError, match="no cash to move"):
        pots.transfer(POT_INTRADAY, POT_MANUAL, "all")


def test_all_never_moves_btc():
    _, pots, trend, _, sm = setup()
    trend.direction = "bullish"
    candle(pots, sm)                       # Trend buys with 99% of its cash
    t = pots.get(POT_TREND)
    btc, cash = t.balances()["BASE"], t.balances()["USDT"]
    assert btc > 0
    pots.transfer(POT_TREND, POT_MANUAL, "all")
    assert t.balances()["BASE"] == btc and t.balances()["USDT"] == pytest.approx(0.0, abs=1e-9)
    assert cash > 0


def test_all_of_new_practice_money_needs_an_amount():
    _, pots, *_ = setup()
    with pytest.raises(TransferError, match="practice money"):
        pots.transfer(UNASSIGNED, POT_MANUAL, "all")


def test_a_number_still_works_and_bad_text_is_refused():
    _, pots, *_ = setup()
    pots.transfer(POT_INTRADAY, POT_MANUAL, 5)
    assert pots.get(POT_INTRADAY).balances()["USDT"] == pytest.approx(7.38071709)
    with pytest.raises(TransferError, match="number"):
        pots.transfer(POT_INTRADAY, POT_MANUAL, "everything")
