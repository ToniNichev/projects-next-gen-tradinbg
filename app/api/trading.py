"""
Trading-control API endpoints.

Routes
------
GET  /api/manual/status            Current position, balances, price
POST /api/manual/buy               Open/scale-in long position
POST /api/manual/sell              Close position / execute bearish signal
POST /api/manual/clear-trades      Wipe all trade history & reset balance
GET  /api/trading/mode             Current trading mode & safety status
POST /api/trading/emergency-stop   Close all positions, halt trading
POST /api/trading/enable           Re-enable automated trading
POST /api/trading/disable          Disable automated trading (soft halt)
POST /api/trading/sync             Sync balances/positions from exchange
"""

import logging
import math
from contextlib import nullcontext
from datetime import datetime, timezone

from flask import Blueprint, jsonify, request

from app.extensions import limiter, require_auth
from app.core.state import get_app_state

try:
    from database import get_database
    DATABASE_AVAILABLE = True
except ImportError:
    DATABASE_AVAILABLE = False

logger = logging.getLogger(__name__)

trading_bp = Blueprint("trading", __name__)

# ---------------------------------------------------------------------------
# Double-click / retry guard for manual buys and sells
# ---------------------------------------------------------------------------
# Each confirmation on the dashboard carries a request_id. If the answer gets
# lost (network blip) and the same confirmation is sent again, the first
# result is returned instead of trading twice. A second buy (or sell) within
# MANUAL_COOLDOWN seconds is refused too, whatever its id (another tab).
MANUAL_COOLDOWN = 10.0
_REPEAT_MEMORY = 600.0
_manual_done: dict = {}            # request_id -> (time, response body)
_manual_last = {"buy": 0.0, "sell": 0.0}


def _manual_guard(side: str, request_id):
    """Call with the trader lock held. Returns a (body, status) to send
    instead of trading, or None to go ahead."""
    import time as _t
    now = _t.time()
    for rid, (at, _) in list(_manual_done.items()):
        if now - at > _REPEAT_MEMORY:
            _manual_done.pop(rid, None)
    if request_id and request_id in _manual_done:
        body = dict(_manual_done[request_id][1])
        body.update(duplicate=True,
                    message=f"Already done: this {side} went through the first time (not repeated)")
        return body, 200
    wait = MANUAL_COOLDOWN - (now - _manual_last[side])
    if wait > 0:
        return {"error": f"A manual {side} went through {MANUAL_COOLDOWN - wait:.0f}s ago. "
                         f"Check the balance, then try again in {wait:.0f}s if you meant a second one."}, 429
    return None


def _manual_done_now(side: str, request_id, body: dict) -> None:
    import time as _t
    now = _t.time()
    _manual_last[side] = now
    if request_id:
        _manual_done[str(request_id)] = (now, body)


def _request_id(params):
    rid = params.get("request_id")
    return str(rid)[:64] if rid else None


def _get_trader_and_lock():
    """Return (trader, lock) from ApplicationState, or (None, None)."""
    app_state = get_app_state()
    return app_state.get_trader(), app_state.get_trader_lock()


def _manual_pot():
    """The manual money pot, or None when the bot runs one account."""
    pots = get_app_state().get_pot_manager()
    if pots is None:
        return None
    from pots import POT_MANUAL
    return pots.get(POT_MANUAL)


def _trade_cap(config) -> float:
    """The smallest per-trade dollar limit automatic buys face (0 = none)."""
    caps = [float(getattr(config, "max_single_trade_usd", 0) or 0)]
    if getattr(config, "require_trade_confirmation", False):
        caps.append(float(getattr(config, "confirmation_threshold_usd", 0) or 0))
    caps = [c for c in caps if c > 0]
    return min(caps) if caps else 0.0


def _get_manual_trader_and_lock():
    """Trader for dashboard trades: the manual pot's, else the only one."""
    pot = _manual_pot()
    if pot is not None:
        return pot.trader, get_app_state().get_trader_lock()
    return _get_trader_and_lock()


def _all_traders():
    """Every trader the bot runs (one per pot, or the single one)."""
    app_state = get_app_state()
    pots = app_state.get_pot_manager()
    if pots is not None:
        return pots.traders()
    trader = app_state.get_trader()
    return [trader] if trader is not None else []


def _get_current_price(exchange, symbol: str) -> float:
    """Fetch live price from exchange, fall back to ApplicationState."""
    try:
        if exchange is not None:
            ticker = exchange.fetch_ticker(symbol)
            return float(ticker["last"])
    except Exception as exc:
        logger.warning("Could not fetch live price: %s", exc)

    # Fallback: last known price from state
    ts = get_app_state().get_trading_state()
    if ts.current_price > 0:
        return ts.current_price

    raise ValueError("No price data available")


def _create_manual_signal(direction: str, price: float, position_size: float, config):
    """Build a synthetic StrategySignal for a manual trade."""
    from strategies.base_strategy import StrategySignal

    if direction == "bullish":
        if config.use_atr_stops:
            atr_est = price * 0.02
            stop_loss = price - atr_est * config.atr_stop_multiplier
        else:
            stop_loss = price * (1 - config.stop_loss_pct)
        take_profit = price * (1 + config.take_profit_pct)
    else:
        if config.use_atr_stops:
            atr_est = price * 0.02
            stop_loss = price + atr_est * config.atr_stop_multiplier
        else:
            stop_loss = price * (1 + config.stop_loss_pct)
        take_profit = price * (1 - config.take_profit_pct)

    return StrategySignal(
        direction=direction,
        price=price,
        confidence=1.0,
        timestamp=datetime.now(timezone.utc),
        strategy_name="Manual",
        stop_loss=stop_loss,
        take_profit=take_profit,
        position_size=position_size,
        indicators={"atr": price * 0.02},
        info={"manual_trade": True, "source": "dashboard"},
    )


# ---------------------------------------------------------------------------
# Manual status
# ---------------------------------------------------------------------------

@trading_bp.route("/api/manual/status")
@limiter.limit("30 per minute")
@require_auth
def get_manual_status():
    trader, lock = _get_manual_trader_and_lock()
    if trader is None:
        return jsonify({"error": "Manual trading not available", "available": False}), 503

    try:
        from config import BotConfig
        config = BotConfig.load()
        exchange = get_app_state().get_exchange()

        with lock:
            price = _get_current_price(exchange, config.symbol)
            balances = trader.get_balances()
            portfolio_value = trader.get_portfolio_value(price)

            position_info = None
            # Captured in the same lock scope as position_info, from the same
            # trader.open_position read - otherwise the websocket thread could
            # open/close the position between this and position_info's build
            # above, giving a response where can_sell and position disagree
            # (e.g. can_sell: true but position: null).
            can_sell = trader.open_position is not None
            if trader.open_position:
                pos = trader.open_position
                unrealised = (price - pos.entry_price) * pos.amount if pos.side == "long" else (pos.entry_price - price) * pos.amount
                position_info = {
                    "side": pos.side,
                    "entry_price": pos.entry_price,
                    "amount": pos.amount,
                    "current_price": price,
                    "unrealized_pnl": unrealised,
                    # Estimated fee to sell it all now (subtract it for "if I sold now")
                    "sell_fee": price * pos.amount * float(getattr(config, "fee_rate", 0.0) or 0.0),
                    "stop_loss": pos.stop_loss,
                    "take_profit": pos.take_profit,
                    "trailing_stop": pos.trailing_stop,
                    "entry_time": pos.entry_time,
                }

        return jsonify({
            "available": True,
            "current_price": price,
            "balances": balances,
            "portfolio_value": portfolio_value,
            "position": position_info,
            # bool() guards against numpy.bool_ (not a `bool` subclass, unlike
            # numpy.float64/int64) leaking in if balances ever hold numpy
            # scalars - that type isn't JSON-serializable and 500s this route.
            # One position per pot: a second buy is refused ("Sell it first"),
            # so don't offer it
            "can_buy": bool(balances["USDT"] > 0 and not can_sell),
            "holding": bool(can_sell),
            "can_sell": bool(can_sell),
            "min_position_size": config.min_position_size,
            "max_position_size": config.max_position_size,
            "pot": "manual" if _manual_pot() is not None else None,
            # The per-trade limit for automatic trades, and whether your
            # Manual buys skip it (read-only: it is set in .env)
            "trade_cap_usd": _trade_cap(config),
            "manual_no_cap": bool(hasattr(trader, "_is_manual_buy") and _manual_pot() is not None
                                  and str(getattr(trader, "pot", "") or "").rsplit("-", 1)[-1] == "manual"),
            # So the dashboard can say exactly what a buy or sell would do
            "plan": _trade_plan(price, config, trader),
        })

    except Exception as exc:
        logger.error("get_manual_status failed: %s", exc, exc_info=True)
        return jsonify({"error": str(exc), "available": False}), 500


def _trade_plan(price: float, config, trader) -> dict:
    """The numbers behind a manual trade: fee, the exchange's rounding and
    minimum, cash really spendable, and the stop / target a buy now gets."""
    plan = {"fee_rate": float(getattr(config, "fee_rate", 0.0) or 0.0),
            "amount_step": 0.00001, "min_order_usd": 1.0,
            "spendable_usd": _available_usdt(trader)}
    try:
        sig = _create_manual_signal("bullish", price, 1.0, config)
        plan["stop_loss"], plan["take_profit"] = float(sig.stop_loss), float(sig.take_profit)
    except Exception:
        pass
    try:  # live: the exchange's real limits
        if hasattr(trader, "get_amount_precision"):
            plan["amount_step"] = 10 ** -int(trader.get_amount_precision())
        if hasattr(trader, "get_min_notional"):
            plan["min_order_usd"] = float(trader.get_min_notional())
    except Exception:
        pass
    return plan


# ---------------------------------------------------------------------------
# Manual buy / sell
# ---------------------------------------------------------------------------

def _available_usdt(trader) -> float:
    """USDT available to spend, respecting the live-trader fee reserve."""
    if hasattr(trader, "get_available_usdt"):
        try:
            return float(trader.get_available_usdt())
        except Exception:
            pass
    return float(getattr(trader, "usdt_balance", 0.0))


@trading_bp.route("/api/manual/buy", methods=["POST"])
@limiter.limit("10 per minute")
@require_auth
def manual_buy():
    """
    Open (or scale into, in paper mode) a long position.

    Request body: ``{"position_size": 0.25}`` — fraction of available USDT.
    Internally we convert that fraction into a BASE-currency amount and call
    ``trader.execute_market_buy(amount, signal)`` which is the only public
    path supported by both PaperTrader and LiveTrader.
    """
    trader, lock = _get_manual_trader_and_lock()
    if trader is None:
        return jsonify({"error": "Trader not available"}), 503

    try:
        from config import BotConfig
        config = BotConfig.load()
        exchange = get_app_state().get_exchange()
        params = request.get_json(silent=True) or {}
        position_size = float(params.get("position_size", config.order_pct))

        # NaN defeats every < / > bound check below (every comparison against
        # NaN is False), so {"position_size": NaN} would otherwise sail
        # through validation, corrupt usdt_balance/base_balance to NaN in
        # paper mode (no recovery short of a restart), and reach
        # ccxt.create_market_buy_order(amount=nan, ...) unvalidated in live
        # mode. Infinity is already correctly rejected by the bound checks
        # below; isfinite() is just the one check that also catches NaN.
        if not math.isfinite(position_size):
            return jsonify({"error": "position_size must be a finite number"}), 400

        if position_size < config.min_position_size:
            return jsonify({
                "error": f"Position size too small (min: {config.min_position_size * 100}%)"
            }), 400
        if position_size > config.max_position_size:
            return jsonify({
                "error": f"Position size too large (max: {config.max_position_size * 100}%)"
            }), 400

        rid = _request_id(params)
        with lock:
            blocked = _manual_guard("buy", rid)
            if blocked:
                return jsonify(blocked[0]), blocked[1]
            # One position per pot: a second buy would leave the first stop
            # order on the exchange next to a new one sized for all the
            # pot's BTC, and together they could sell other pots' coins
            pos = getattr(trader, "open_position", None)
            if pos is not None:
                return jsonify({
                    "error": "The Manual pot already holds BTC "
                             f"({float(pos.amount):.8f} BTC bought at ${float(pos.entry_price):,.2f}). "
                             "Sell it first, then buy again.",
                    "holding": True,
                }), 409
            available = _available_usdt(trader)
            if available <= 0:
                return jsonify({"error": "Insufficient USDT balance"}), 400

            price = _get_current_price(exchange, config.symbol)
            if price <= 0:
                return jsonify({"error": "Invalid market price"}), 502

            notional = available * position_size
            base_amount = notional / price
            signal = _create_manual_signal("bullish", price, position_size, config)

            if hasattr(trader, "last_refusal"):
                trader.last_refusal = None
            trade = trader.execute_market_buy(amount=base_amount, signal=signal)
            if not trade:
                why = getattr(trader, "last_refusal", None)
                return jsonify({
                    "error": (f"Not bought: {why}" if why else
                              "Trade execution failed (see server logs for "
                              "validation reason; check balance, min notional, "
                              "daily limits, max single-trade cap)."),
                    "reason": why,
                }), 400

            _sync_state_after_trade(trader, trade)
            # Captured inside the lock: the websocket thread can mutate
            # balances the instant it's released, so reading this after
            # `with lock:` exits could report a balance inconsistent with
            # the trade just executed.
            balances = trader.get_balances()
            body = {
                "success": True,
                "trade": trade.to_dict(),
                "message": "Buy order executed successfully",
                "balances": balances,
            }
            _manual_done_now("buy", rid, body)

        return jsonify(body)

    except Exception as exc:
        logger.error("manual_buy failed: %s", exc, exc_info=True)
        return jsonify({"error": str(exc)}), 500


@trading_bp.route("/api/manual/sell", methods=["POST"])
@limiter.limit("10 per minute")
@require_auth
def manual_sell():
    """
    Close the currently open long position via a market sell.

    Spot trading has no shorting, so a sell with no open position is a
    deliberate 400 — the dashboard should hide the button in that case.
    """
    trader, lock = _get_manual_trader_and_lock()
    if trader is None:
        return jsonify({"error": "Trader not available"}), 503

    try:
        from config import BotConfig
        config = BotConfig.load()
        exchange = get_app_state().get_exchange()
        rid = _request_id(request.get_json(silent=True) or {})

        with lock:
            blocked = _manual_guard("sell", rid)
            if blocked:
                return jsonify(blocked[0]), blocked[1]
            position = trader.open_position
            if not position or getattr(position, "side", None) != "long":
                return jsonify({
                    "error": "No open long position to close (spot trading "
                             "does not support short selling)."
                }), 400

            price = _get_current_price(exchange, config.symbol)
            if price <= 0:
                return jsonify({"error": "Invalid market price"}), 502

            signal = _create_manual_signal("bearish", price, config.order_pct, config)

            trade = trader.execute_market_sell(
                amount=position.amount,
                signal=signal,
                exit_reason="manual",
                is_closing_sell=True,
            )
            if not trade:
                return jsonify({
                    "error": "Trade execution failed (see server logs for "
                             "validation reason)."
                }), 400

            _sync_state_after_trade(trader, trade)
            # See manual_buy for why: capture while still holding the lock.
            balances = trader.get_balances()
            body = {
                "success": True,
                "trade": trade.to_dict(),
                "message": "Position closed successfully",
                "balances": balances,
            }
            _manual_done_now("sell", rid, body)

        return jsonify(body)

    except Exception as exc:
        logger.error("manual_sell failed: %s", exc, exc_info=True)
        return jsonify({"error": str(exc)}), 500


def _sync_state_after_trade(trader, trade=None) -> None:
    """Update ApplicationState after a manual trade."""
    try:
        app_state = get_app_state()
        pots = app_state.get_pot_manager()
        if pots is not None:
            pot = _manual_pot()
            if pot is not None and trade is not None:
                pots.record_trade(pot, trade)
            # The main account panels show the Trend Hold pot, not this one
            if trader is not app_state.get_trader():
                return
        pos = trader.open_position
        app_state.update_trading_state(
            usdt_balance=trader.usdt_balance,
            base_balance=trader.base_balance,
            position_open=pos is not None,
            position_entry_price=pos.entry_price if pos else 0.0,
            position_amount=pos.amount if pos else 0.0,
            position_side="long" if pos else "none",
            stop_loss=pos.stop_loss if pos else 0.0,
            take_profit=pos.take_profit if pos else 0.0,
            trailing_stop=pos.trailing_stop if pos else 0.0,
        )
    except Exception as exc:
        logger.warning("State sync after trade failed: %s", exc)


# ---------------------------------------------------------------------------
# Clear trades
# ---------------------------------------------------------------------------

@trading_bp.route("/api/manual/clear-trades", methods=["POST"])
@limiter.limit("5 per minute")
@require_auth
def clear_all_trades():
    if not DATABASE_AVAILABLE:
        return jsonify({"error": "Database not available"}), 503

    try:
        db = get_database()
        from config import BotConfig
        config = BotConfig.load()
        initial = config.initial_usdt
        # Wiping the records while real BTC is held would forget it (the pots
        # would say "all cash" and buy again with money that isn't there)
        if str(config.trading_mode).lower() != "paper":
            return jsonify({"success": False,
                            "error": "Clearing trades only works in paper mode: the records "
                                     "of real trades must be kept"}), 403

        trader, lock = _get_trader_and_lock()
        # Hold the lock across the WHOLE operation (DB wipe + in-memory
        # reset), not just the reset. Without this, a websocket-driven trade
        # landing between the DB clear and the lock acquire would write a
        # trade/position row into the just-cleared tables, and this
        # function's balance reset below would then clobber that trade's
        # in-memory effect - leaving an orphaned DB row inconsistent with
        # the reset balance.
        lock_ctx = lock if (trader and lock) else nullcontext()
        with lock_ctx:
            stats_before = db.get_trade_stats()
            count_before = stats_before["total_trades"]
            deleted = db.clear_all_trades()
            deleted_pos = db.clear_all_positions()

            if deleted != count_before:
                return jsonify({"error": f"Clear inconsistency: expected {count_before}, deleted {deleted}"}), 500

            pots = get_app_state().get_pot_manager()
            if pots is not None:
                db.clear_pot_transfers()
                for pot in pots.pots.values():
                    pot.trader.usdt_balance = pot.budget
                    pot.trader.base_balance = 0.0
                    pot.trader.open_position = None
                    pot.start_value = pot.budget
                initial = pots.get("trend").budget
            elif trader and lock:
                trader.usdt_balance = initial
                trader.base_balance = 0.0
                trader.open_position = None
                trader.total_trades = 0
                trader.winning_trades = 0
                trader.total_pnl = 0.0

        if trader and lock:
            get_app_state().update_trading_state(
                usdt_balance=initial,
                base_balance=0.0,
                position_open=False,
                position_entry_price=0.0,
                position_amount=0.0,
                position_side="none",
                stop_loss=0.0,
                take_profit=0.0,
                trailing_stop=0.0,
            )

        return jsonify({
            "success": True,
            "message": f"Cleared {deleted} trades and {deleted_pos} positions. Balance reset to ${initial:.2f}",
            "count": deleted,
            "positions_cleared": deleted_pos,
            "balance_reset": initial,
        })

    except Exception as exc:
        logger.error("clear_all_trades failed: %s", exc, exc_info=True)
        return jsonify({"error": str(exc)}), 500


# ---------------------------------------------------------------------------
# Trading mode / emergency stop / enable / disable / sync
# ---------------------------------------------------------------------------

@trading_bp.route("/api/trading/mode")
@limiter.limit("30 per minute")
@require_auth
def get_trading_mode():
    try:
        from config import BotConfig
        config = BotConfig.load()
        trader, _ = _get_trader_and_lock()
        is_live = hasattr(trader, "mode") if trader else False

        resp = {
            "configured_mode": config.trading_mode,
            "live_trading_enabled": config.live_trading_enabled,
            "is_live_trader": is_live,
        }
        if is_live and trader:
            resp.update({
                "actual_mode": trader.mode.value,
                "trading_enabled": getattr(trader, "trading_enabled", True),
                "emergency_stop": getattr(trader, "emergency_stop", False),
                "daily_trades": getattr(trader, "daily_trades", 0),
                "daily_pnl": getattr(trader, "daily_pnl", 0.0),
                "total_pnl": getattr(trader, "total_pnl", 0.0),
            })
        else:
            resp.update({"actual_mode": "paper", "trading_enabled": True, "emergency_stop": False})

        return jsonify(resp)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@trading_bp.route("/api/trading/emergency-stop", methods=["POST"])
@limiter.limit("5 per minute")
@require_auth
def trigger_emergency_stop():
    trader, lock = _get_trader_and_lock()
    if trader is None:
        return jsonify({"error": "Trader not available"}), 503

    try:
        # silent=True matters more here than anywhere else in this file: this
        # is the panic button, and the most natural way to call it - a
        # bodyless POST, or a fetch() with no explicit Content-Type - used to
        # raise a 415/400 from get_json() BEFORE trigger_emergency_stop() was
        # ever reached, swallowed by the except below into a generic 500 with
        # trading left running. Match manual_buy's already-correct pattern.
        params = request.get_json(silent=True) or {}
        close_positions = params.get("close_positions", True)

        with lock:
            others_open = False
            for t in _all_traders():
                t.trigger_emergency_stop(close_positions=close_positions)
                if t is not trader and t.open_position is not None:
                    others_open = True
            # Ground truth: both LiveTrader and PaperTrader clear
            # open_position only when the closing sell actually succeeded, so
            # don't trust close_positions as a proxy for "it worked".
            still_open = trader.open_position is not None
            pos = trader.open_position

        get_app_state().update_trading_state(
            trading_enabled=False,
            emergency_stop=True,
            position_open=still_open,
            position_entry_price=pos.entry_price if still_open else 0.0,
            position_amount=pos.amount if still_open else 0.0,
            position_side="long" if still_open else "none",
            stop_loss=pos.stop_loss if still_open else 0.0,
            take_profit=pos.take_profit if still_open else 0.0,
            trailing_stop=pos.trailing_stop if still_open else 0.0,
        )

        close_failed = close_positions and (still_open or others_open)
        message = "EMERGENCY STOP TRIGGERED"
        if close_failed:
            message += " — WARNING: position close FAILED, manual intervention required"

        return jsonify({
            "success": not close_failed,
            "message": message,
            "positions_closed": close_positions and not still_open,
            "trading_enabled": False,
        }), (200 if not close_failed else 502)
    except Exception as exc:
        logger.error("emergency_stop failed: %s", exc, exc_info=True)
        return jsonify({"error": str(exc)}), 500


@trading_bp.route("/api/trading/enable", methods=["POST"])
@limiter.limit("5 per minute")
@require_auth
def enable_trading():
    trader, lock = _get_trader_and_lock()
    if trader is None:
        return jsonify({"error": "Trader not available"}), 503

    try:
        with lock:
            for t in _all_traders():
                if hasattr(t, "emergency_stop") and t.emergency_stop:
                    if hasattr(t, "reset_emergency_stop"):
                        t.reset_emergency_stop()
                t.enable_trading()

        get_app_state().update_trading_state(trading_enabled=True, emergency_stop=False)
        return jsonify({"success": True, "message": "Trading enabled", "trading_enabled": True})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@trading_bp.route("/api/trading/disable", methods=["POST"])
@limiter.limit("5 per minute")
@require_auth
def disable_trading():
    trader, lock = _get_trader_and_lock()
    if trader is None:
        return jsonify({"error": "Trader not available"}), 503

    try:
        with lock:
            for t in _all_traders():
                t.disable_trading()

        get_app_state().update_trading_state(trading_enabled=False)
        return jsonify({"success": True, "message": "Trading disabled", "trading_enabled": False})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@trading_bp.route("/api/trading/sync", methods=["POST"])
@limiter.limit("10 per minute")
@require_auth
def sync_exchange():
    trader, lock = _get_trader_and_lock()
    if trader is None:
        return jsonify({"error": "Trader not available"}), 503
    if not hasattr(trader, "sync_balances"):
        return jsonify({"error": "Not available in paper trading mode"}), 400

    try:
        with lock:
            for t in _all_traders():
                if t is not trader and hasattr(t, "sync_balances"):
                    t.sync_balances()
                    t.sync_positions()
            balances = trader.sync_balances()
            position = trader.sync_positions()

        return jsonify({
            "success": True,
            "balances": balances,
            "position": {
                "side": position.side,
                "amount": position.amount,
                "entry_price": position.entry_price,
                "stop_loss": position.stop_loss,
                "take_profit": position.take_profit,
            } if position else None,
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500
