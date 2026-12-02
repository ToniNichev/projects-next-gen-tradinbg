"""Intraday (RSI + BB) uptrend filter: buy only while the last daily close is
above its N-day average. Off (0) by default; sells are never blocked."""
import math
import time

import pytest

from app.api import pot_settings
from strategies.rsi_bb_strategy import RSIBollingerBandsStrategy

H = 3_600_000
D = 24 * H


def hourly(drop: bool):
    """150 hourly candles ending now: wavy, then a sharp drop (buy) or a sharp rise (sell)."""
    t0 = (int(time.time() * 1000) // H - 150) * H
    out, p = [], 100.0
    for i in range(150):
        p = 100 + math.sin(i / 3) if i < 140 else p * (0.985 if drop else 1.015)
        out.append([t0 + i * H, p, p * 1.002, p * 0.998, p, 10.0 if i < 140 else 30.0])
    return out


class FakeExchange:
    """Daily candles for the last 300 days: rising (last close above the average) or falling."""

    def __init__(self, rising: bool, fail: bool = False):
        self.rising, self.fail, self.calls = rising, fail, 0

    def fetch_ohlcv(self, symbol, timeframe, since=None, limit=1000):
        assert timeframe == "1d"
        self.calls += 1
        if self.fail:
            raise RuntimeError("exchange down")
        today = int(time.time() * 1000) // D * D
        days = [today - k * D for k in range(300, -1, -1)]
        out = []
        for k, ts in enumerate(days):
            if ts < since:
                continue
            close = 50_000 + (k * 100 if self.rising else -k * 100)
            out.append([ts, close, close, close, close, 1.0])
        return out[:limit]


def strat(days):
    return RSIBollingerBandsStrategy({"use_atr_stops": False, "trend_filter_days": days})


def test_off_by_default_never_reads_daily_candles():
    ex = FakeExchange(rising=False)
    sig = RSIBollingerBandsStrategy({"use_atr_stops": False}).compute_signal(ex, "BTC/USD", "1h", hourly(True))
    assert sig.direction == "bullish"
    assert ex.calls == 0 and "trend_filter" not in sig.info


def test_downtrend_blocks_the_buy():
    sig = strat(100).compute_signal(FakeExchange(rising=False), "BTC/USD", "1h", hourly(True))
    assert sig.direction == "neutral" and sig.confidence == 0
    assert sig.position_size == 0 and sig.stop_loss == 0 and sig.take_profit == 0
    assert sig.info["trend_filter"] == "down" and sig.info["trend_blocked_buy"] is True
    assert sig.indicators["trend_daily_close"] < sig.indicators["trend_average"]


def test_uptrend_lets_the_buy_through():
    sig = strat(100).compute_signal(FakeExchange(rising=True), "BTC/USD", "1h", hourly(True))
    assert sig.direction == "bullish" and sig.stop_loss > 0
    assert sig.info["trend_filter"] == "up" and sig.info["trend_blocked_buy"] is False


def test_sell_signal_is_never_blocked():
    sig = strat(100).compute_signal(FakeExchange(rising=False), "BTC/USD", "1h", hourly(False))
    assert sig.direction == "bearish"
    assert sig.info["trend_blocked_buy"] is False


def test_no_daily_data_means_no_buy():
    sig = strat(100).compute_signal(FakeExchange(rising=True, fail=True), "BTC/USD", "1h", hourly(True))
    assert sig.direction == "neutral"
    assert sig.info["trend_blocked_buy"] is True and "exchange down" in sig.info["trend_filter_error"]


def test_changing_the_length_takes_effect_without_restart():
    s, ex = strat(100), FakeExchange(rising=False)
    s.compute_signal(ex, "BTC/USD", "1h", hourly(True))
    s.trend_filter_days = 50  # what reload_config does after a settings change
    sig = s.compute_signal(ex, "BTC/USD", "1h", hourly(True))
    assert s._trend.ma_days == 50 and "trend_average" in sig.indicators
    s.trend_filter_days = 0
    assert "trend_filter" not in s.compute_signal(ex, "BTC/USD", "1h", hourly(True)).info


def test_setting_on_the_strategies_page():
    from strategies.constants import StrategyNames
    assert "strategy_rsi_bb_trend_filter_days" in pot_settings.POT_FIELDS[StrategyNames.RSI_BB_MEAN_REVERSION]
    assert pot_settings.from_display("strategy_rsi_bb_trend_filter_days", 0) == 0
    assert pot_settings.from_display("strategy_rsi_bb_trend_filter_days", 100) == 100
    for bad in (-1, 401, 50.5):
        with pytest.raises(ValueError):
            pot_settings.from_display("strategy_rsi_bb_trend_filter_days", bad)
    assert pot_settings.more_of("strategy_rsi_bb_trend_filter_days")


def test_config_carries_the_setting():
    from config import BotConfig
    cfg = BotConfig.load()
    assert "trend_filter_days" in cfg.get_strategy_configs()["rsi_bb"]
