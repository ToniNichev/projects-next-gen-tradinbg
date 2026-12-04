"""
Live Trader - Execute real orders on Binance.US

This module provides live trading capabilities with:
- Market order execution
- Order status tracking
- Position synchronization
- Pre-trade validation
- Safety limits and controls
"""

import logging
import math
import time
import uuid
from dataclasses import dataclass, asdict
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_DOWN
from typing import Callable, Dict, List, Optional, TYPE_CHECKING
from enum import Enum

import ccxt

if TYPE_CHECKING:
    from strategies.base_strategy import StrategySignal

try:
    from database import DatabaseManager, Trade as DBTrade, Position as DBPosition
    from database import LIVE_POSITION_TAG
    DATABASE_AVAILABLE = True
except ImportError:
    DATABASE_AVAILABLE = False
    LIVE_POSITION_TAG = "live_trader"

# A stop more than 80% below entry means "no stop": skip the exchange order.
NO_STOP_BELOW_FRACTION = 0.2

# The exchange stop's limit price sits this far below its trigger. At 0.2%
# a fast drop could trigger the stop and leave it resting unfilled below the
# market; 0.75% still caps the extra slippage while it fills in a quick move.
STOP_LIMIT_GAP = 0.0075

# After an unclear order reply where the exchange said "no such order",
# wait this long and ask again before sending it a second time: a market
# order that was still queued could otherwise fill twice.
LOST_ORDER_RECHECK_SECONDS = 3.0


# ---------------------------------------------------------------------------
# Retry / order-status helpers (module-level so they're easy to unit-test)
# ---------------------------------------------------------------------------

_TRANSIENT_CCXT_ERRORS = (
    ccxt.NetworkError,
    ccxt.RequestTimeout,
    ccxt.ExchangeNotAvailable,
    ccxt.DDoSProtection,
)

# Errors that should NEVER be retried — they indicate a permanent rejection
# (bad credentials, insufficient funds, malformed order).  Listing them
# explicitly so a future ccxt update doesn't silently widen the retry net.
_PERMANENT_CCXT_ERRORS = (
    ccxt.AuthenticationError,
    ccxt.PermissionDenied,
    ccxt.AccountSuspended,
    ccxt.InsufficientFunds,
    ccxt.InvalidOrder,
    ccxt.BadSymbol,
)

# Binance error codes that never succeed on retry, whatever ccxt calls them.
# ccxt reports -2015 ("Invalid API-key, IP, or permissions for action") as
# DDoSProtection - a transient error - once the key has worked before in the
# session, so a key without trading permission was retried as a network blip.
_PERMANENT_BINANCE_CODES = ('"code":-2015', '"code":-2014', '"code":-1022')

# Repeat an identical order-failure alert at most this often
_ORDER_ALERT_REPEAT_SECONDS = 6 * 3600

_TERMINAL_ORDER_STATUSES = {"closed", "canceled", "expired", "rejected"}


class OrderStateUnknown(Exception):
    """An order request got no clear answer and the exchange can't tell us
    whether it went through. It may have filled."""


class StopCancelError(Exception):
    """The exchange stop order couldn't be cancelled and we don't know for
    sure that it is gone. It may still sell the coins, so nothing else may
    be sold or re-armed against them until this is sorted out."""


def _permanent_by_code(exc: Exception) -> bool:
    text = str(exc).replace(" ", "")
    return any(code in text for code in _PERMANENT_BINANCE_CODES)

# Persists in ``StrategyConfig`` alongside user strategy keys — internal only.
_PEAK_PORTFOLIO_EQUITY_KEY = "BOT_INTERNAL_PEAK_PORTFOLIO_EQUITY"


def _retry_call(
    fn: Callable,
    *args,
    attempts: int = 3,
    delay: float = 1.0,
    backoff: float = 2.0,
    logger: Optional[logging.Logger] = None,
    description: str = "exchange call",
    **kwargs,
):
    """
    Run ``fn(*args, **kwargs)`` retrying on transient ccxt errors only.

    Permanent errors (auth, insufficient funds, invalid order) are re-raised
    immediately so the caller can surface a clean failure to the operator
    instead of silently waiting through retries.

    Backoff is exponential: ``delay * backoff**attempt`` capped at the final
    iteration.  This is the same shape ``BOT_API_RETRY_*`` config implies.
    """
    log = logger or logging.getLogger(__name__)
    last_exc: Optional[Exception] = None

    for attempt in range(1, attempts + 1):
        try:
            return fn(*args, **kwargs)
        except _PERMANENT_CCXT_ERRORS as exc:
            log.error("%s rejected by exchange (permanent): %s", description, exc)
            raise
        except _TRANSIENT_CCXT_ERRORS as exc:
            if _permanent_by_code(exc):
                log.error("%s rejected by exchange (permanent): %s", description, exc)
                raise ccxt.PermissionDenied(str(exc)) from exc
            last_exc = exc
            if attempt == attempts:
                log.error(
                    "%s failed after %d attempts: %s",
                    description, attempts, exc,
                )
                raise
            sleep_for = delay * (backoff ** (attempt - 1))
            log.warning(
                "%s transient error on attempt %d/%d (%s); retrying in %.1fs",
                description, attempt, attempts, exc, sleep_for,
            )
            time.sleep(sleep_for)

    # Defensive — should be unreachable because of the raise inside the loop.
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"{description} failed without a captured exception")


def _wait_for_order_terminal(
    exchange,
    order_id: str,
    symbol: str,
    *,
    timeout_seconds: float = 10.0,
    poll_interval: float = 0.5,
    retry_attempts: int = 3,
    retry_delay: float = 1.0,
    logger: Optional[logging.Logger] = None,
) -> Dict:
    """
    Poll ``fetch_order`` until the order reaches a terminal state.

    Market orders on Binance.US usually fill instantly, but the response to
    ``create_market_*_order`` can return *before* all fills are accounted
    for, leaving ``filled`` < ``amount`` and ``status='open'``.  This helper
    waits up to ``timeout_seconds`` for the order to settle so callers always
    work with the final fill price and amount.

    Returns the final order dict from ccxt.  If the timeout elapses, returns
    the latest snapshot (the caller decides what to do — partial-fill is a
    valid live state and must not silently be treated as full).
    """
    log = logger or logging.getLogger(__name__)
    deadline = time.monotonic() + timeout_seconds
    last_order: Optional[Dict] = None

    while True:
        last_order = _retry_call(
            exchange.fetch_order,
            order_id, symbol,
            attempts=retry_attempts,
            delay=retry_delay,
            logger=log,
            description=f"fetch_order({order_id})",
        )
        status = (last_order or {}).get("status")
        if status in _TERMINAL_ORDER_STATUSES:
            return last_order
        if time.monotonic() >= deadline:
            log.warning(
                "Order %s still %s after %.1fs (filled=%.8f / %.8f); "
                "returning latest snapshot",
                order_id, status, timeout_seconds,
                float((last_order or {}).get("filled", 0.0)),
                float((last_order or {}).get("amount", 0.0)),
            )
            return last_order
        time.sleep(poll_interval)


class TradingMode(Enum):
    """Trading execution modes"""
    PAPER = "paper"      # Simulated trades (no real orders)
    DRY_RUN = "dry_run"  # Real signals, logged but not executed
    LIVE = "live"        # Real order execution


class OrderStatus(Enum):
    """Order status states"""
    PENDING = "pending"
    OPEN = "open"
    CLOSED = "closed"
    CANCELED = "canceled"
    EXPIRED = "expired"
    REJECTED = "rejected"
    PARTIALLY_FILLED = "partially_filled"


@dataclass
class OrderRecord:
    """Record of an order placed on the exchange"""
    order_id: str
    client_order_id: Optional[str]
    symbol: str
    side: str  # 'buy' or 'sell'
    order_type: str  # 'market', 'limit'
    amount: float
    price: Optional[float]  # Filled price for market orders
    filled: float
    remaining: float
    status: str
    timestamp: str
    fee: Optional[float] = None
    fee_currency: Optional[str] = None
    average_price: Optional[float] = None
    trades: Optional[List[Dict]] = None
    
    def to_dict(self) -> Dict:
        return asdict(self)


@dataclass
class TradeRecord:
    """Record of a completed trade"""
    side: str
    price: float
    amount: float
    notional: float
    fee: float
    slippage: float
    usdt_balance: float
    base_balance: float
    timestamp: str
    signal: Dict[str, object]
    exit_reason: Optional[str] = None
    pnl: Optional[float] = None
    order_id: Optional[str] = None
    
    def to_dict(self) -> Dict:
        return asdict(self)


@dataclass
class LivePosition:
    """Tracks an open position with risk management"""
    side: str  # 'long' or 'short'
    entry_price: float
    amount: float
    entry_time: str
    stop_loss: float
    take_profit: float
    trailing_stop: float
    initial_trailing_stop_pct: float
    entry_order_id: Optional[str] = None
    highest_price: float = 0.0
    lowest_price: float = 0.0
    # Binance STOP_LOSS_LIMIT order id — cancelled before any intentional market sell
    exchange_stop_order_id: Optional[str] = None


class LiveTrader:
    """
    Execute real orders on Binance.US with safety controls.
    
    Features:
    - Market order execution via CCXT
    - Order status tracking and polling
    - Position synchronization with exchange
    - Pre-trade validation (balance, limits, sizes)
    - Daily loss limit enforcement
    - Max trades per day limit
    - Comprehensive logging
    """

    # Money pot this trader keeps (pots.py); None = the whole exchange account
    pot: Optional[str] = None

    def __init__(
        self,
        exchange,
        config,
        mode: TradingMode = TradingMode.PAPER,
        db_manager: Optional['DatabaseManager'] = None,
    ):
        """
        Initialize LiveTrader.
        
        Args:
            exchange: CCXT exchange instance (binanceus)
            config: BotConfig instance
            mode: Trading mode (paper, dry_run, live)
            db_manager: Optional database manager for persistence
        """
        self.exchange = exchange
        self.config = config
        self.mode = mode
        # A dry run is a rehearsal: simulated balance and position, and
        # nothing written to the database the paper bot also uses.
        self.db_manager = None if mode == TradingMode.DRY_RUN else db_manager
        self.logger = logging.getLogger(__name__)
        
        # Symbol info (populated on first use)
        self._market_info: Optional[Dict] = None
        
        # Position tracking
        self.open_position: Optional[LivePosition] = None
        
        # Balance tracking (synced from exchange)
        self.usdt_balance: float = 0.0
        self.base_balance: float = 0.0
        self.reserved_balance: float = 0.0  # Reserved for fees
        if mode == TradingMode.DRY_RUN:
            self.usdt_balance = float(config.initial_usdt)
        # Capital the daily loss limit is measured against (a pot uses its own)
        self.initial_usdt: float = float(config.initial_usdt)
        
        # Order tracking
        self.pending_orders: Dict[str, OrderRecord] = {}
        self.completed_orders: List[OrderRecord] = []
        
        # Daily limits tracking
        self.daily_trades: int = 0
        self.daily_pnl: float = 0.0
        self.daily_reset_time: datetime = self._get_daily_reset_time()
        
        # Statistics
        self.total_trades: int = 0
        self.winning_trades: int = 0
        self.total_pnl: float = 0.0
        
        # Safety flags
        self.trading_enabled: bool = True
        self.emergency_stop: bool = False

        # Retry / partial-fill polling settings (read from config so the
        # operator can tune them without code changes; sane defaults match
        # ``BOT_API_RETRY_*`` documented in env.example).
        self.retry_attempts: int = int(getattr(config, "api_retry_attempts", 3) or 3)
        self.retry_delay: float = float(getattr(config, "api_retry_delay_seconds", 1.0) or 1.0)
        self.order_poll_timeout: float = float(getattr(config, "order_poll_timeout_seconds", 10.0) or 10.0)
        self.order_poll_interval: float = float(getattr(config, "order_poll_interval_seconds", 0.5) or 0.5)

        # DB-row id for the current open position so we can update it as the
        # trailing stop ratchets and close it cleanly on exit.
        self.db_position_id: Optional[int] = None

        # When true, ``validate_trade`` rejects new *buys* only (drawdown rule).
        # Sells that reduce risk remain permitted.
        self.portfolio_buy_halt: bool = False

        # Set when an order filled on the exchange but couldn't be recorded:
        # this trader's books may be wrong, so it does no trades at all until
        # a person checks the account and clears it. (Pots save it.)
        self.needs_check: Optional[str] = None
        # Set by the pot manager when the pots don't match the exchange:
        # {"cash": bool, "btc": bool, "text": str}. Cash short -> no buys;
        # BTC short -> no buys and no sells.
        self.pots_mismatch: Optional[Dict] = None
        self.last_refusal: Optional[str] = None  # why the last order wasn't sent

        self.logger.info(f"LiveTrader initialized in {mode.value} mode")

        # Try to restore an existing open position from the database before
        # any other startup sync.  This is the source of truth for what the
        # bot considers "its own" — see ``sync_positions`` for the orphan-
        # balance guard that depends on this.
        if self.db_manager:
            try:
                self._restore_position_from_db()
            except Exception as exc:
                self.logger.warning(
                    "Could not restore open position from DB: %s", exc,
                )

        self._restore_safety_state()

        if not self.DEFER_STARTUP_STOP_SYNC:
            self.startup_stop_sync()

    # Account-wide switches from the dashboard, saved so a restart keeps them
    _EMERGENCY_KEY = "BOT_INTERNAL_EMERGENCY_STOP"
    _DISABLED_KEY = "BOT_INTERNAL_TRADING_DISABLED"

    def _save_flag(self, key: str, on: bool, what: str) -> None:
        if not self.db_manager or self.mode != TradingMode.LIVE:
            return
        try:
            self.db_manager.set_strategy_config(key, "true" if on else "false", "str", "risk",
                                                f"Internal: {what} (kept across restarts)")
        except Exception as exc:
            self.logger.error("Could not save %s: %s", what, exc)

    def _read_flag(self, key: str) -> bool:
        row = self.db_manager.get_strategy_config(key)
        return bool(row and str(row.value).lower() == "true")

    def _restore_safety_state(self) -> None:
        """After a restart: keep the emergency stop / disabled trading, and
        count today's trades and result again. These lived only in memory,
        so a crash used to switch trading back on and reset the daily loss
        limit mid-day (audit, 2026-11-02)."""
        if not self.db_manager or self.mode != TradingMode.LIVE:
            return
        try:
            if self._read_flag(self._EMERGENCY_KEY):
                self.emergency_stop = True
                self.trading_enabled = False
                self.logger.critical("Emergency stop is still on (from before the restart)")
            elif self._read_flag(self._DISABLED_KEY):
                self.trading_enabled = False
                self.logger.warning("Trading is still disabled (from before the restart)")
        except Exception as exc:
            self.logger.error("Could not read the saved trading switches: %s", exc)
        try:
            midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            today = self.db_manager.get_trades(
                limit=500, start_date=midnight.replace(tzinfo=None), pot=self.pot, live=True,
            )
            self.daily_trades = len(today)
            self.daily_pnl = sum(float(t.pnl) for t in today if t.side == "sell" and t.pnl is not None)
            if today:
                self.logger.info("Today so far: %d trades, result $%.2f", self.daily_trades, self.daily_pnl)
        except Exception as exc:
            self.logger.error("Could not count today's trades: %s", exc)

    # A money pot's cash is restored after this class's __init__ (and cash
    # moves after that), so a pot runs startup_stop_sync() itself once its
    # books are complete. Booking a stop sale earlier would save the trade
    # with the wrong balances.
    DEFER_STARTUP_STOP_SYNC = False

    def startup_stop_sync(self) -> None:
        """At start-up: first find out whether the exchange stop sold the
        coins while the bot was down (and book it), then re-arm the stop.
        Re-arming used to cancel first and, when the stop had already
        filled, lose that sale."""
        if not (
            self.mode == TradingMode.LIVE
            and self.open_position
            and getattr(self.config, "exchange_stop_loss_enabled", True)
        ):
            return
        try:
            self.check_exchange_stop_filled()
        except Exception as exc:
            self.logger.warning("Could not check the exchange stop at start-up: %s", exc)
        if self.open_position is None:
            return
        try:
            self._sync_exchange_protective_stop()
        except Exception as exc:
            self.logger.warning(
                "Could not re-arm exchange protective stop after startup restore: %s",
                exc,
            )

    def _get_daily_reset_time(self) -> datetime:
        """Get the next daily reset time (midnight UTC)"""
        now = datetime.now(timezone.utc)
        tomorrow = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        return tomorrow
    
    def _check_daily_reset(self):
        """Reset daily counters if past reset time"""
        now = datetime.now(timezone.utc)
        if now >= self.daily_reset_time:
            self.logger.info("Resetting daily trade counters")
            self.daily_trades = 0
            self.daily_pnl = 0.0
            self.daily_reset_time = self._get_daily_reset_time()
    
    def _get_market_info(self) -> Dict:
        """Get market info for the trading symbol"""
        if self._market_info is None:
            self.exchange.load_markets()
            symbol = self.config.symbol
            if symbol not in self.exchange.markets:
                raise ValueError(f"Symbol {symbol} not found on exchange")
            self._market_info = self.exchange.markets[symbol]
        return self._market_info
    
    def get_min_order_size(self) -> float:
        """Get minimum order size for the symbol"""
        market = self._get_market_info()
        limits = market.get('limits', {})
        amount_limits = limits.get('amount', {})
        return float(amount_limits.get('min', 0.0001))
    
    def get_min_notional(self) -> float:
        """Get minimum notional value for orders"""
        market = self._get_market_info()
        limits = market.get('limits', {})
        cost_limits = limits.get('cost', {})
        return float(cost_limits.get('min', 10.0))  # Binance.US typically $10 min
    
    def get_price_precision(self) -> int:
        """Get price precision for the symbol"""
        market = self._get_market_info()
        return market.get('precision', {}).get('price', 2)
    
    def get_amount_precision(self) -> int:
        """Get amount precision for the symbol"""
        market = self._get_market_info()
        return market.get('precision', {}).get('amount', 8)
    
    def round_amount(self, amount: float) -> float:
        """Round amount to exchange precision"""
        precision = self.get_amount_precision()
        factor = 10 ** precision
        return float(Decimal(str(amount)).quantize(
            Decimal(str(1 / factor)), rounding=ROUND_DOWN
        ))
    
    def round_price(self, price: float) -> float:
        """Round price to exchange precision"""
        precision = self.get_price_precision()
        return round(price, precision)
    
    # =========================================================================
    # Balance Management
    # =========================================================================
    
    def sync_balances(self) -> Dict[str, float]:
        """
        Sync balances from exchange.
        
        Returns:
            Dict with USDT and BASE balances
        """
        if self.mode == TradingMode.DRY_RUN:
            self.reserved_balance = self.usdt_balance * 0.001
            return {
                "USDT": self.usdt_balance,
                "BASE": self.base_balance,
                "USDT_total": self.usdt_balance,
                "BASE_total": self.base_balance,
            }

        try:
            balance = self.exchange.fetch_balance()

            # Quote currency balance (e.g. USDT for BTC/USDT, USD for BTC/USD).
            # Derived from the configured pair rather than hardcoded, since
            # Binance.US keeps USD and USDT in separate wallets and the quote
            # side of ``self.config.symbol`` is whichever one actually funds
            # orders on this pair.
            quote_currency = self.config.symbol.split('/')[1]
            quote_info = balance.get(quote_currency, {})
            self.usdt_balance = float(quote_info.get('free', 0.0))
            usdt_total = float(quote_info.get('total', 0.0))

            # Extract base currency balance (e.g., BTC)
            base_currency = self.config.symbol.split('/')[0]
            base_info = balance.get(base_currency, {})
            self.base_balance = float(base_info.get('free', 0.0))
            base_total = float(base_info.get('total', 0.0))

            # Reserve some quote currency for fees (0.1%)
            self.reserved_balance = self.usdt_balance * 0.001

            self.logger.info(
                f"Balances synced: {quote_currency}={self.usdt_balance:.2f} (total={usdt_total:.2f}), "
                f"{base_currency}={self.base_balance:.8f} (total={base_total:.8f})"
            )

            return {
                "USDT": self.usdt_balance,
                "BASE": self.base_balance,
                "USDT_total": usdt_total,
                "BASE_total": base_total,
            }
            
        except Exception as e:
            self.logger.error(f"Failed to sync balances: {e}")
            raise
    
    def get_balances(self) -> Dict[str, float]:
        """Get current balances"""
        return {"USDT": self.usdt_balance, "BASE": self.base_balance}
    
    def get_available_usdt(self) -> float:
        """Get USDT available for trading (minus reserve)"""
        return max(0, self.usdt_balance - self.reserved_balance)
    
    def get_portfolio_value(self, current_price: float) -> float:
        """Calculate total portfolio value"""
        return self.usdt_balance + (self.base_balance * current_price)
    
    # =========================================================================
    # Position Synchronization
    # =========================================================================
    
    def sync_positions(self) -> Optional[LivePosition]:
        """
        Synchronise the in-memory position with persistent state.

        Source-of-truth order:

        1. If the bot has an open position record in the database, that is
           the authoritative state — including stop-loss, take-profit and
           the current trailing-stop level.  We restore it and only verify
           that the exchange still holds enough base currency to back it.
        2. If there is **no** DB-tracked open position but the exchange
           account holds base currency above the minimum order size, we
           do **not** auto-adopt that balance.  It almost certainly came
           from outside the bot (manual trade, deposit, another tool) and
           selling it on a stop-loss could destroy user funds.  We log a
           loud warning and return ``None``.  An operator who explicitly
           wants the bot to take ownership can use a dedicated
           "claim_orphan_balance" flow (not yet implemented) or open a
           position via the dashboard.
        """
        if self.mode == TradingMode.DRY_RUN:
            return self.open_position

        try:
            self.sync_balances()
            base_currency = self.config.symbol.split("/")[0]
            min_position = self.get_min_order_size()

            # 1. Prefer DB state.
            db_position = self._restore_position_from_db()
            if db_position is not None:
                if self.base_balance + 1e-8 < db_position.amount:
                    self.logger.error(
                        "Exchange %s balance (%.8f) is less than the bot's "
                        "tracked position (%.8f). The position will be "
                        "trimmed to the available balance to avoid an "
                        "oversold attempt; investigate immediately.",
                        base_currency, self.base_balance, db_position.amount,
                    )
                    db_position.amount = self.base_balance
                return db_position

            # 2. No DB record.  Refuse to adopt any pre-existing balance.
            if self.base_balance > min_position:
                self.logger.warning(
                    "Exchange holds %.8f %s but bot has no recorded position. "
                    "NOT auto-adopting this balance; trading will only act on "
                    "positions opened by the bot itself.",
                    self.base_balance, base_currency,
                )

            self.open_position = None
            self.db_position_id = None
            return None

        except Exception as e:
            self.logger.error(f"Failed to sync positions: {e}")
            return None

    # ------------------------------------------------------------------
    # Database persistence
    # ------------------------------------------------------------------

    def _restore_position_from_db(self) -> Optional[LivePosition]:
        """If the DB has an open position row, hydrate it into ``self``."""
        if not self.db_manager:
            return None
        try:
            # live=True: only rows this module opened. The paper bot shares
            # the table, and its simulated position must never be treated
            # as real coins on the exchange.
            open_positions = self.db_manager.get_open_positions(live=True, pot=self.pot)
        except Exception as exc:
            self.logger.error("Failed to read open positions from DB: %s", exc)
            return None

        if not open_positions:
            return None

        # Multiple open positions are not supported in spot mode; close all
        # but the most recent in the DB to converge on a single source of
        # truth.  This is conservative — we only update flags, not balances.
        if len(open_positions) > 1:
            self.logger.warning(
                "%d open positions in DB; using the most recent and closing "
                "the others as orphaned.", len(open_positions),
            )
            for stale in open_positions[:-1]:
                try:
                    self.db_manager.update_position(
                        stale.id,
                        {"is_open": False, "exit_reason": "orphan_cleanup"},
                    )
                except Exception as exc:
                    self.logger.error(
                        "Could not flag stale DB position %s as closed: %s",
                        stale.id, exc,
                    )

        db_pos = open_positions[-1]
        raw_stop_oid = getattr(db_pos, "exchange_stop_order_id", None)
        stop_oid = raw_stop_oid.strip() if isinstance(raw_stop_oid, str) else raw_stop_oid
        stop_oid = stop_oid or None

        position = LivePosition(
            side=db_pos.side or "long",
            entry_price=float(db_pos.entry_price),
            amount=float(db_pos.amount),
            entry_time=db_pos.entry_time.isoformat() if db_pos.entry_time else datetime.now(timezone.utc).isoformat(),
            stop_loss=float(db_pos.stop_loss) if db_pos.stop_loss else 0.0,
            take_profit=float(db_pos.take_profit) if db_pos.take_profit else 0.0,
            trailing_stop=float(db_pos.trailing_stop) if db_pos.trailing_stop else 0.0,
            initial_trailing_stop_pct=self.config.trailing_stop_pct,
            entry_order_id=None,
            highest_price=float(db_pos.highest_price or db_pos.entry_price),
            lowest_price=float(db_pos.lowest_price or 0.0),
            exchange_stop_order_id=stop_oid,
        )
        self.open_position = position
        self.db_position_id = db_pos.id
        self.logger.info(
            "Restored open position from DB: %s %.8f @ $%.2f "
            "(SL=$%.2f TP=$%.2f trailing=$%.2f) row_id=%s exchange_stop=%s",
            position.side, position.amount, position.entry_price,
            position.stop_loss, position.take_profit, position.trailing_stop,
            db_pos.id,
            stop_oid or "none",
        )
        self._alert_if_restored_without_stop(position, db_pos.id)
        return position

    # Row already alerted about (a start restores the position twice)
    _no_stop_alerted_row = None

    def _alert_if_restored_without_stop(self, position: LivePosition, row_id) -> None:
        """A restored position with no stop saved at all sits unprotected, and
        nothing else says so. Trend Hold's "no stop" is a tiny price, not
        zero, so it doesn't count. No stop is placed here: the right price
        isn't known."""
        if self.mode != TradingMode.LIVE or position.side != "long":
            return
        if self._effective_protective_trigger(position) > 0 or self._no_stop_alerted_row == row_id:
            return
        self._no_stop_alerted_row = row_id
        self.logger.critical(
            "Restored position row %s has no stop saved: %.8f @ $%.2f is unprotected.",
            row_id, position.amount, position.entry_price,
        )
        try:
            from notify import send_notification

            send_notification(
                "🚨 Position has no stop",
                f"{self.config.symbol}{f' ({self.pot})' if self.pot else ''}: the saved position "
                f"({position.amount:.8f} bought at ${position.entry_price:,.2f}) has no stop price, "
                "so nothing sells it if the price falls. Check it on the dashboard.",
                severity="critical",
            )
        except Exception:
            pass

    def _save_position_to_db(self, position: LivePosition) -> None:
        """Insert a new open position row and remember its id."""
        if not self.db_manager:
            return
        try:
            entry_time = position.entry_time
            if isinstance(entry_time, str):
                try:
                    entry_time = datetime.fromisoformat(entry_time.replace("Z", "+00:00"))
                except ValueError:
                    entry_time = datetime.now(timezone.utc)

            row = self.db_manager.add_position({
                "side": position.side,
                "entry_price": position.entry_price,
                "entry_time": entry_time,
                "amount": position.amount,
                "stop_loss": position.stop_loss,
                "take_profit": position.take_profit,
                "trailing_stop": position.trailing_stop,
                "highest_price": position.highest_price,
                "lowest_price": position.lowest_price,
                "is_open": True,
                "strategy_name": LIVE_POSITION_TAG,
                "exchange_stop_order_id": position.exchange_stop_order_id,
                "pot": self.pot,
            })
            self.db_position_id = row.id
            self.logger.debug("Saved open position to DB row %s", row.id)
        except Exception as exc:
            # DB failure must not abort a real order that already executed.
            self.logger.error("Failed to persist open position: %s", exc, exc_info=True)

    def _update_open_position_in_db(self) -> None:
        """Push current trailing-stop / highest_price back to the DB row."""
        if not self.db_manager or not self.db_position_id or not self.open_position:
            return
        try:
            self.db_manager.update_position(self.db_position_id, {
                "trailing_stop": self.open_position.trailing_stop,
                "highest_price": self.open_position.highest_price,
                "stop_loss": self.open_position.stop_loss,
                "take_profit": self.open_position.take_profit,
                "amount": self.open_position.amount,
                "exchange_stop_order_id": self.open_position.exchange_stop_order_id,
            })
        except Exception as exc:
            self.logger.error("Failed to update open position in DB: %s", exc)

    def _close_position_in_db(
        self,
        exit_price: float,
        exit_reason: str,
        pnl: Optional[float],
    ) -> None:
        """Mark the DB row closed with exit price + P&L."""
        if not self.db_manager or not self.db_position_id:
            return
        try:
            entry_cost = 0.0
            if self.open_position:
                entry_cost = self.open_position.amount * self.open_position.entry_price
            pnl_pct = (pnl / entry_cost * 100.0) if (pnl is not None and entry_cost > 0) else None

            self.db_manager.update_position(self.db_position_id, {
                "exit_price": exit_price,
                "exit_time": datetime.now(timezone.utc),
                "exit_reason": exit_reason,
                "pnl": pnl,
                "pnl_percent": pnl_pct,
                "is_open": False,
                "exchange_stop_order_id": None,
            })
        except Exception as exc:
            self.logger.error("Failed to mark DB position closed: %s", exc)
        finally:
            self.db_position_id = None

    # ------------------------------------------------------------------
    # Exchange-native protective stop (Binance spot STOP_LOSS_LIMIT)
    # ------------------------------------------------------------------

    def _effective_protective_trigger(self, pos: LivePosition) -> float:
        """Price level at which a protective sell should trigger (long)."""
        trigger = float(pos.stop_loss)
        # The trailing level is set at entry even when trailing is off; only
        # count it when the bot actually uses a trailing stop.
        if self.config.use_trailing_stop:
            trigger = max(trigger, float(pos.trailing_stop))
        return trigger

    def _cancel_exchange_protective_stop(self) -> Optional[TradeRecord]:
        """Cancel the STOP_LOSS_LIMIT resting on the exchange, then make sure
        of what it did. If it sold some or all of the coins first, that sale
        is booked and returned.

        Raises StopCancelError when the stop may still be resting (the cancel
        failed and the exchange can't confirm the order is done). The order
        id is kept, so it is checked again later instead of forgotten.
        """
        if not self.open_position or not self.open_position.exchange_stop_order_id:
            return None
        oid = self.open_position.exchange_stop_order_id
        sym = self.config.symbol
        cancel_error = None
        order = None
        try:
            order = _retry_call(
                self.exchange.cancel_order,
                oid, sym,
                attempts=self.retry_attempts,
                delay=self.retry_delay,
                logger=self.logger,
                description=f"cancel_protective_stop({oid})",
            )
            self.logger.info("Cancelled exchange protective stop order %s", oid)
        except Exception as exc:
            cancel_error = exc
            self.logger.warning(
                "Could not cancel protective stop %s (may already be filled): %s; checking it",
                oid, exc,
            )
        order = order if isinstance(order, dict) else {}

        # A cancel reply may not say how much sold first; ask for the order.
        if cancel_error is not None or order.get("filled") is None:
            try:
                fetched = _retry_call(
                    self.exchange.fetch_order, oid, sym,
                    attempts=self.retry_attempts, delay=self.retry_delay,
                    logger=self.logger, description=f"fetch_order(stop {oid})",
                )
                if isinstance(fetched, dict) and fetched:
                    order = fetched
            except Exception as exc:
                if cancel_error is not None:
                    raise StopCancelError(
                        f"stop order {oid} could not be cancelled ({cancel_error}) "
                        f"or looked up ({exc})"
                    ) from exc
                self.logger.warning("Stop %s cancelled; could not look it up (%s)", oid, exc)

        status = order.get("status")
        filled = float(order.get("filled") or 0.0)
        if cancel_error is not None and status not in _TERMINAL_ORDER_STATUSES:
            raise StopCancelError(
                f"stop order {oid} could not be cancelled and is still '{status or 'unknown'}' "
                f"({cancel_error})"
            )
        if filled > 0:
            # It sold before the cancel: book it (no new stop here; the
            # caller decides what to do with what's left)
            return self._book_stop_fill(order, oid, rearm=False)
        self.open_position.exchange_stop_order_id = None
        self._update_open_position_in_db()
        return None

    def wants_exchange_stop(self) -> bool:
        """Live, holding, and the strategy has a real stop: this position
        should have a stop order resting on the exchange."""
        pos = self.open_position
        if self.mode != TradingMode.LIVE or not pos or pos.side != "long":
            return False
        if not getattr(self.config, "exchange_stop_loss_enabled", True):
            return False
        return self._effective_protective_trigger(pos) >= pos.entry_price * NO_STOP_BELOW_FRACTION

    def _sync_exchange_protective_stop(self) -> None:
        """
        Place a STOP_LOSS_LIMIT sell that mirrors the higher of the fixed
        stop-loss and the trailed stop.  Only in LIVE mode with the feature
        flag enabled.

        Failure logs a warning but does not unwind the spot position — the
        in-process ``update_position`` loop remains the last line of defence.
        """
        if self.mode != TradingMode.LIVE:
            return
        if not getattr(self.config, "exchange_stop_loss_enabled", True):
            return
        if not self.open_position or self.open_position.side != "long":
            return
        # The coins may already be sold (an order with no clear answer, or the
        # pots short of BTC): a new stop would rest on another pot's coins and
        # could sell them. Wait until a person has checked the account.
        blocked = self._stop_blocked_reason()
        if blocked:
            self.logger.warning("Not placing an exchange stop: %s", blocked)
            return

        pos = self.open_position
        trigger = self._effective_protective_trigger(pos)
        if trigger < pos.entry_price * NO_STOP_BELOW_FRACTION:
            # The strategy has no real stop (Trend Hold exits on the trend
            # rule). Placing one at a near-zero price would be rejected by the
            # exchange and fire a false "unprotected" alert on every buy.
            try:
                self._cancel_exchange_protective_stop()
            except StopCancelError as exc:
                self.logger.error("Old exchange stop may still be resting: %s", exc)
                return
            self.logger.info(
                "No exchange protective stop: strategy stop $%.2f is more than "
                "%.0f%% below entry $%.2f (treated as no stop).",
                trigger, (1 - NO_STOP_BELOW_FRACTION) * 100, pos.entry_price,
            )
            return
        trigger = self.round_price(trigger)
        # Binance requires limit < stop for auction — sell limit slightly
        # below the trigger so that when the stop fires, the limit rests
        # inside executable range.
        limit_px = self.round_price(trigger * (1 - STOP_LIMIT_GAP))
        if limit_px >= trigger:
            limit_px = self.round_price(trigger * (1 - 2 * STOP_LIMIT_GAP))

        # Replace existing bracket. If the old stop can't be confirmed gone,
        # keep it: a second stop would try to sell the same coins twice.
        try:
            self._cancel_exchange_protective_stop()
        except StopCancelError as exc:
            self.logger.error("Keeping the existing exchange stop: %s", exc)
            return
        pos = self.open_position
        if pos is None:
            return  # the old stop had already sold everything
        qty = self._full_close_amount(self.round_amount(pos.amount))
        if qty <= 0:
            return

        try:
            # See execute_market_buy for why: one clientOrderId reused across
            # every retry of this logical order placement.
            client_order_id = f"stop{uuid.uuid4().hex[:24]}"
            order = _retry_call(
                self.exchange.create_order,
                self.config.symbol,
                "STOP_LOSS_LIMIT",
                "sell",
                qty,
                limit_px,
                {
                    "stopPrice": trigger,
                    "timeInForce": "GTC",
                    "newClientOrderId": client_order_id,
                },
                attempts=self.retry_attempts,
                delay=self.retry_delay,
                logger=self.logger,
                description="STOP_LOSS_LIMIT protective sell",
            )
            oid = str(order.get("id", "") or "")
            if oid:
                pos.exchange_stop_order_id = oid
            self._update_open_position_in_db()
            self.logger.info(
                "Exchange protective stop armed: qty=%.8f trigger=$%.4f limit=$%.4f order=%s",
                qty, trigger, limit_px, oid or "?",
            )
        except Exception as exc:
            # Placing the real exchange-side stop is the only protection if
            # this process itself goes down (crash, OOM, host reboot) - a
            # materially different risk than a failed software exit, which
            # already alerts critically via _alert_protective_exit_failed.
            # This path used to only log, so an operator relying on push
            # notifications would never find out their position is actually
            # unprotected on the exchange side.
            self.logger.critical(
                "Failed to place exchange protective STOP_LOSS_LIMIT: %s. "
                "Software stops still active, but this position has NO "
                "exchange-side protection if the bot process goes down.",
                exc,
                exc_info=True,
            )
            try:
                from notify import send_notification

                send_notification(
                    "🚨 Exchange protective stop FAILED to place",
                    f"{self.config.symbol}: could not place the exchange-side "
                    f"STOP_LOSS_LIMIT order ({exc}). The bot's own software "
                    f"stop-loss/take-profit is still active, but this "
                    f"position has no protection if the process goes down.",
                    severity="critical",
                )
            except Exception:
                pass

    def _stop_blocked_reason(self) -> Optional[str]:
        if getattr(self, "needs_check", None):
            return f"this pot needs a check first ({self.needs_check})"
        if (getattr(self, "pots_mismatch", None) or {}).get("btc"):
            return "the pots claim more BTC than the exchange holds"
        return None

    def unbooked_stop_fill(self) -> float:
        """BTC this pot's exchange stop has sold that isn't booked yet: a stop
        that is part-filled and still resting (the price gapped through its
        limit), or one that filled since the last look. The pots still count
        those coins, so the account check must allow for them."""
        pos = self.open_position
        if self.mode != TradingMode.LIVE or not pos or not pos.exchange_stop_order_id:
            return 0.0
        try:
            order = self.exchange.fetch_order(pos.exchange_stop_order_id, self.config.symbol) or {}
            filled = float(order.get("filled") or 0.0)
        except Exception as exc:
            # Can't tell: at most the whole position could have sold
            self.logger.warning("Could not look up exchange stop %s: %s", pos.exchange_stop_order_id, exc)
            filled = pos.amount
        return max(0.0, min(filled, pos.amount))

    def check_exchange_stop_filled(self, rearm: bool = True) -> Optional[TradeRecord]:
        """Did the stop order resting on the exchange sell our coins?

        The exchange fires it the moment the price touches it (often mid-
        hour); the bot only looks once per closed candle. Without this check
        the bot kept "holding" coins the exchange had already sold: its next
        sell failed and the position was stuck.

        Filled -> book the sale (real price and fee) and return it.
        Cancelled/expired with nothing filled -> place a new stop.
        Still waiting -> None.
        """
        if self.mode != TradingMode.LIVE:
            return None
        pos = self.open_position
        if not pos or not pos.exchange_stop_order_id:
            return None
        oid = pos.exchange_stop_order_id
        symbol = self.config.symbol
        order = _retry_call(
            self.exchange.fetch_order, oid, symbol,
            attempts=self.retry_attempts, delay=self.retry_delay,
            logger=self.logger, description=f"fetch_order(stop {oid})",
        ) or {}
        status = order.get("status")
        filled = float(order.get("filled") or 0.0)

        if status not in _TERMINAL_ORDER_STATUSES:
            return None  # still resting (or filling); look again next candle
        if filled <= 0:
            self.logger.warning(
                "Exchange stop %s ended as '%s' without selling; placing a new one", oid, status,
            )
            pos.exchange_stop_order_id = None
            self._update_open_position_in_db()
            if rearm:
                self._sync_exchange_protective_stop()
            return None

        return self._book_stop_fill(order, oid, rearm=rearm)

    @staticmethod
    def _fill_time(order: Dict, after: Optional[str] = None) -> str:
        """When the exchange filled the order (ISO, UTC). The bot may only
        notice a stop fill at its next hourly check, so "now" would put the
        sale up to an hour late on the chart. Falls back to now. after: the
        position's entry time; a fill can't come before the buy."""
        now = datetime.now(timezone.utc)
        earliest = now - timedelta(days=7)
        try:
            entry = datetime.fromisoformat(str(after).replace("Z", "+00:00"))
            if entry.tzinfo is None:
                entry = entry.replace(tzinfo=timezone.utc)
            earliest = max(earliest, entry)
        except (TypeError, ValueError):
            pass
        info = order.get("info") or {}
        for ms in (order.get("lastTradeTimestamp"), info.get("updateTime")):
            try:
                t = datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc)
            except (TypeError, ValueError, OverflowError, OSError):
                continue
            # Ignore anything odd: in the future, before the buy, or over a week old
            if earliest <= t <= now + timedelta(minutes=1):
                return t.isoformat()
        return now.isoformat()

    def _book_stop_fill(self, order: Dict, oid: str, rearm: bool = True) -> TradeRecord:
        """Book coins the exchange stop sold. rearm: place a new stop for
        whatever is left (not when the caller is about to sell it)."""
        pos = self.open_position
        symbol = self.config.symbol
        filled = float(order.get("filled") or 0.0)
        fill_price = float(order.get("average") or order.get("price") or 0.0)
        if fill_price <= 0:
            fill_price = float(order.get("stopPrice") or pos.stop_loss)
        notional = filled * fill_price
        try:
            fee_info = self._order_fee(order)
        except Exception:
            fee_info = order.get("fee") or {}
        fee = float(fee_info["cost"]) if fee_info.get("cost") is not None else notional * self.config.fee_rate
        fee_currency = fee_info.get("currency")
        quote = symbol.split("/")[1].upper()
        fee_in_quote = fee if (fee_currency or quote).upper() == quote else 0.0

        pnl = filled * (fill_price - pos.entry_price) - fee_in_quote
        self.total_pnl += pnl
        self.daily_pnl += pnl
        if pnl > 0:
            self.winning_trades += 1

        try:
            self.sync_balances()
        except Exception as exc:
            self.logger.warning("Balance refresh after exchange stop failed: %s", exc)
        self._apply_fill("sell", filled, notional, fee, fee_currency, filled)

        trade = TradeRecord(
            side="sell",
            price=fill_price,
            amount=filled,
            notional=notional,
            fee=fee,
            slippage=max(0.0, float(pos.stop_loss) - fill_price),
            usdt_balance=self.usdt_balance,
            base_balance=self.base_balance,
            timestamp=self._fill_time(order, after=pos.entry_time),
            signal={},
            exit_reason="stop_loss",
            pnl=pnl,
            order_id=str(order.get("id") or oid),
        )

        pos.exchange_stop_order_id = None
        if filled + 1e-10 >= pos.amount or self._is_dust(pos.amount - filled, fill_price):
            self._close_position_in_db(fill_price, "stop_loss", pnl)
            self.open_position = None
        else:
            pos.amount = self.round_amount(pos.amount - filled)
            self._update_open_position_in_db()
            if rearm:
                self._sync_exchange_protective_stop()

        self.daily_trades += 1
        self.total_trades += 1
        self._log_trade(trade)
        self.logger.info(
            "Exchange stop %s sold %.8f @ $%.2f (fee=$%.4f P&L=$%.2f)",
            oid, filled, fill_price, fee, pnl,
        )
        return trade

    # ------------------------------------------------------------------
    # Peak portfolio equity → drawdown kill-switch (buys only)
    # ------------------------------------------------------------------

    def _check_portfolio_peak_drawdown(self, side: str, price: float) -> tuple[bool, str]:
        if side != "buy":
            return True, ""
        if not getattr(self.config, "portfolio_drawdown_kill_enabled", True):
            return True, ""
        if not self.db_manager:
            return True, ""
        peak_key = f"{_PEAK_PORTFOLIO_EQUITY_KEY}_{self.pot}" if self.pot else _PEAK_PORTFOLIO_EQUITY_KEY
        try:
            row = self.db_manager.get_strategy_config(peak_key)
            peak = float(row.value) if row and row.value else 0.0
        except Exception as exc:
            if self.mode == TradingMode.LIVE:
                # Real money: without the best value the loss limit can't be
                # checked, so don't buy (it used to let the buy through)
                self.logger.error("Could not read the loss-limit best value: %s", exc)
                return False, "Couldn't check the loss limit (database error), so not buying"
            self.logger.debug("Could not read peak equity: %s", exc)
            return True, ""

        equity = float(self.usdt_balance) + float(self.base_balance) * float(price)
        if peak <= 0 or equity > peak:
            peak = max(peak, equity) if peak > 0 else equity
            try:
                self.db_manager.set_strategy_config(
                    peak_key,
                    str(peak),
                    "float",
                    "risk",
                    "Internal: peak portfolio equity (USDT) for drawdown limit",
                )
            except Exception as exc:
                self.logger.warning("Could not persist peak equity: %s", exc)

        if peak <= 0:
            return True, ""
        dd = (peak - equity) / peak
        max_dd = float(self.config.max_portfolio_drawdown)
        if dd >= max_dd:
            self.portfolio_buy_halt = True
            try:
                from notify import send_notification

                send_notification(
                    "Portfolio drawdown halt",
                    f"Peak ${peak:.2f}  current equity ${equity:.2f}  "
                    f"DD {dd * 100:.2f}% (limit {max_dd * 100:.2f}%). "
                    f"New buys disabled; sells still allowed.",
                    severity="critical",
                )
            except Exception:
                pass
            return (
                False,
                f"Portfolio drawdown {dd * 100:.2f}% from peak exceeds "
                f"{max_dd * 100:.2f}% — new buys disabled",
            )
        return True, ""
    
    # =========================================================================
    # Pre-Trade Validation
    # =========================================================================
    
    def _is_manual_buy(self, signal) -> bool:
        """A buy from the dashboard's Manual Trading panel on the Manual pot."""
        info = getattr(signal, "info", None) or {}
        pot = str(getattr(self, "pot", "") or "")
        return (info.get("manual_trade") is True and info.get("source") == "dashboard"
                and pot.rsplit("-", 1)[-1] == "manual")

    def validate_trade(
        self,
        side: str,
        amount: float,
        price: float,
        *,
        is_closing_sell: bool = False,
        is_emergency_close: bool = False,
        is_manual: bool = False,
    ) -> tuple[bool, str]:
        """
        Validate trade before execution.

        Args:
            side: 'buy' or 'sell'
            amount: Amount to trade
            price: Current price
            is_closing_sell: True for any sell that reduces or closes an
                existing position — software stop-loss/take-profit/trailing
                -stop exits, a signal-reversal close, or a manual sell.
                Bypasses the entry-side risk gates (trading_enabled, daily
                trade/loss limits, max-single-trade cap, confirmation
                threshold): those exist to stop *new* risk from being taken,
                not to trap the risk engine — or the operator — inside a
                position it is trying to exit. Does NOT bypass
                emergency_stop; once that is set, only the emergency-stop's
                own close (``is_emergency_close``) may sell.
            is_emergency_close: True only for the single closing sell issued
                by ``trigger_emergency_stop``. Implies ``is_closing_sell``
                and additionally bypasses ``emergency_stop`` itself — without
                this the panic button would be a no-op, since it always
                fires while ``self.emergency_stop`` is already True. Balance
                and minimum-size checks still apply in all cases since those
                reflect what the exchange will actually accept.
            is_manual: True only for a buy you confirmed yourself in the
                dashboard's Manual Trading panel (the Manual pot). Skips the
                max-single-trade cap and the confirmation threshold: both exist
                to stop an unattended strategy from sizing a buy wrong, and the
                Manual pot can only spend the cash you moved into it. Every
                other check still applies.

        Returns:
            (is_valid, error_message)
        """
        # NaN/inf defeat every < / > check below (comparisons against NaN are
        # always False), so this must be unconditional - not even emergency
        # closes should ever place an order with a non-finite amount/price.
        # Defense-in-depth for app/api/trading.py's manual_buy isfinite()
        # check, and the only guard at all for the automated signal path.
        if not (math.isfinite(amount) and math.isfinite(price)):
            return False, f"Non-finite amount ({amount}) or price ({price})"

        bypass_entry_gates = is_closing_sell or is_emergency_close

        # Books may be wrong: no trades of any kind until a person checks
        if self.needs_check:
            return False, f"Trading is stopped until you check the account: {self.needs_check}"
        mismatch = self.pots_mismatch
        if mismatch:
            if side == "buy":
                return False, f"Buying is stopped: the pots don't match the exchange ({mismatch.get('text')})"
            if mismatch.get("btc"):
                return False, f"Selling is stopped: the pots claim more BTC than the exchange holds ({mismatch.get('text')})"

        if not is_emergency_close:
            # Check emergency stop
            if self.emergency_stop:
                return False, "Emergency stop is active"

        if not bypass_entry_gates:
            # Check if trading is enabled
            if not self.trading_enabled:
                return False, "Trading is disabled"

        if side == "buy" and self.portfolio_buy_halt:
            return (
                False,
                "New buys halted — portfolio drawdown reached the configured limit earlier",
            )

        ok_peak, peak_msg = self._check_portfolio_peak_drawdown(side, price)
        if not ok_peak:
            return False, peak_msg

        # Check daily reset
        self._check_daily_reset()

        if not bypass_entry_gates:
            # Check daily trade limit
            max_trades = getattr(self.config, 'max_trades_per_day', 10)
            if self.daily_trades >= max_trades:
                return False, f"Daily trade limit reached ({max_trades})"

            # Check daily loss limit
            max_daily_loss = self.initial_usdt * self.config.max_portfolio_drawdown
            if self.daily_pnl < -max_daily_loss:
                return False, f"Daily loss limit reached (${abs(self.daily_pnl):.2f})"

        # Check minimum order size
        min_amount = self.get_min_order_size()
        if amount < min_amount:
            return False, f"Amount {amount} below minimum {min_amount}"

        # Check minimum notional value
        notional = amount * price
        min_notional = self.get_min_notional()
        if notional < min_notional:
            return False, f"Notional ${notional:.2f} below minimum ${min_notional:.2f}"

        if not bypass_entry_gates and not is_manual:
            # Hard cap on single-trade USD size. Documented in env.example as
            # BOT_MAX_SINGLE_TRADE_USD. Enforced here so that automated signals
            # cannot ever submit an order larger than the operator-configured
            # ceiling, even if a strategy mis-sizes a position.
            max_single_trade_usd = getattr(self.config, "max_single_trade_usd", 0.0) or 0.0
            if max_single_trade_usd > 0 and notional > max_single_trade_usd:
                return False, (
                    f"Notional ${notional:.2f} exceeds max single-trade cap "
                    f"${max_single_trade_usd:.2f} (BOT_MAX_SINGLE_TRADE_USD)"
                )

            # Confirmation gate. In the absence of an interactive confirmation
            # channel, BOT_REQUIRE_TRADE_CONFIRMATION=true blocks any automated
            # trade above BOT_CONFIRMATION_THRESHOLD_USD; the operator must
            # explicitly raise the threshold or disable confirmation before
            # such a trade can run unattended.
            require_confirmation = getattr(self.config, "require_trade_confirmation", False)
            confirmation_threshold = getattr(self.config, "confirmation_threshold_usd", 0.0) or 0.0
            if require_confirmation and notional > confirmation_threshold:
                return False, (
                    f"Notional ${notional:.2f} exceeds confirmation threshold "
                    f"${confirmation_threshold:.2f} (BOT_REQUIRE_TRADE_CONFIRMATION=true). "
                    f"Lower position size, raise BOT_CONFIRMATION_THRESHOLD_USD, or set "
                    f"BOT_REQUIRE_TRADE_CONFIRMATION=false."
                )

        # Check balance for buys
        if side == 'buy':
            available = self.get_available_usdt()
            required = notional * 1.001  # Add 0.1% for fees
            if required > available:
                return False, f"Insufficient USDT: need ${required:.2f}, have ${available:.2f}"
        
        # Check balance for sells
        if side == 'sell':
            if amount > self.base_balance:
                return False, f"Insufficient balance: need {amount}, have {self.base_balance}"
        
        return True, ""
    
    # =========================================================================
    # Order Execution
    # =========================================================================
    
    def execute_market_buy(
        self,
        amount: float,
        signal: Optional["StrategySignal"] = None,
    ) -> Optional[TradeRecord]:
        """
        Execute a market buy order.
        
        Args:
            amount: Amount of base currency to buy
            signal: Optional strategy signal that triggered the trade
            
        Returns:
            TradeRecord if successful, None otherwise
        """
        # LIVE: one position at a time. Buying on top of an open one would leave
        # its stop order on the exchange next to a new one for the pot's whole
        # BTC, and together they could sell other pots' coins.
        if self.mode == TradingMode.LIVE and self.open_position is not None:
            msg = "already holds a position; sell it before buying again"
            self.logger.warning("Refused BUY: %s", msg)
            self.last_refusal = msg
            return None

        symbol = self.config.symbol
        
        # Get current price for validation
        ticker = self.exchange.fetch_ticker(symbol)
        current_price = float(ticker['ask'])
        
        # Round amount to exchange precision
        amount = self.round_amount(amount)
        
        # Validate trade (a buy you confirmed in Manual Trading skips the
        # per-trade caps meant for unattended strategies)
        is_valid, error_msg = self.validate_trade('buy', amount, current_price,
                                                  is_manual=self._is_manual_buy(signal))
        if not is_valid:
            self.logger.warning(f"Trade validation failed: {error_msg}")
            self.last_refusal = error_msg
            return None
        
        # DRY_RUN mode - log but don't execute
        if self.mode == TradingMode.DRY_RUN:
            self.logger.info(
                f"[DRY_RUN] Would BUY {amount} {symbol} @ ~${current_price:.2f} "
                f"(notional: ${amount * current_price:.2f})"
            )
            return self._simulate_market_buy(amount, current_price, signal)
        
        # PAPER mode - simulate
        if self.mode == TradingMode.PAPER:
            return self._simulate_market_buy(amount, current_price, signal)
        
        # LIVE mode - execute real order
        try:
            self.logger.info(f"Executing MARKET BUY: {amount} {symbol}")

            # One clientOrderId generated BEFORE the retry loop, reused across
            # every attempt of this logical order (see _place_order).
            client_order_id = f"buy{uuid.uuid4().hex[:24]}"
            order = self._place_order(
                self.exchange.create_market_buy_order, "buy", amount, client_order_id,
            )

        except _PERMANENT_CCXT_ERRORS as exc:
            # Permanent rejection — surface as a clean failure, not a crash.
            self.logger.error("Market BUY rejected by exchange: %s", exc)
            self._alert_order_failed("buy", amount, exc)
            return None
        except OrderStateUnknown as e:
            self.logger.critical("Market BUY: %s", e)
            self._alert_order_unknown("buy", amount, e)
            self.flag_needs_check(f"a buy may or may not have gone through ({str(e)[:120]})")
            raise
        except Exception as e:
            self.logger.error(f"Market buy failed: {e}", exc_info=True)
            self._alert_order_failed("buy", amount, e)
            raise

        # The exchange accepted the order: from here on the coins are ours.
        return self._book_buy(order, amount, current_price, signal)
    
    def _book_buy(
        self,
        order: Dict,
        amount: float,
        current_price: float,
        signal: Optional["StrategySignal"] = None,
    ) -> Optional[TradeRecord]:
        """Book a buy the exchange accepted: wait for the fill, then record
        the fee, balances, position and trade. The coins are already bought
        when this runs, so a failure here is reported loudly."""
        symbol = self.config.symbol
        try:
            return self._book_buy_unchecked(order, amount, current_price, signal)
        except Exception as exc:
            self.logger.critical(
                "BUY order %s filled on the exchange but could not be recorded: %s",
                order.get("id"), exc, exc_info=True,
            )
            try:
                from notify import send_notification
                who = f"{self.pot} pot" if self.pot else "the bot"
                send_notification(
                    "Buy filled but not recorded",
                    f"Order {order.get('id')} for {who} bought {symbol} on the exchange, "
                    f"but the bot could not record it ({exc}). Check the pots before the "
                    f"next hourly check.",
                    severity="critical",
                )
            except Exception:
                pass
            self.flag_needs_check(f"buy order {order.get('id')} filled but wasn't recorded")
            raise

    def flag_needs_check(self, reason: str) -> None:
        """Stop all trading by this trader until a person clears it."""
        self.needs_check = reason
        self.logger.critical("Trading stopped until checked: %s", reason)
        try:
            self._save_needs_check()
        except Exception as exc:
            self.logger.error("Could not save the 'needs check' flag: %s", exc)

    def clear_needs_check(self) -> None:
        self.needs_check = None
        try:
            self._save_needs_check()
        except Exception as exc:
            self.logger.error("Could not save the cleared 'needs check' flag: %s", exc)

    def _save_needs_check(self) -> None:
        """Pots save the flag so a restart keeps it (pots.py)."""

    def adopt_filled_buy(self, order_id: str, signal: Optional["StrategySignal"] = None) -> Optional[TradeRecord]:
        """Record a buy that filled on the exchange but was never booked
        (e.g. the bot crashed reading the reply)."""
        order = self.exchange.fetch_order(order_id, self.config.symbol)
        if order.get("side") != "buy" or not float(order.get("filled") or 0):
            raise ValueError(f"order {order_id} is not a filled buy")
        price = float(order.get("average") or order.get("price") or 0)
        return self._book_buy(order, float(order.get("amount") or order["filled"]), price, signal)

    def _book_buy_unchecked(self, order, amount, current_price, signal):
        symbol = self.config.symbol
        order_record = self._parse_order(order)

        # Poll until the order reaches a terminal state so partial fills
        # are accounted for instead of silently treated as full.
        order_id = order_record.order_id
        if order_id:
            try:
                final_order = _wait_for_order_terminal(
                    self.exchange, order_id, symbol,
                    timeout_seconds=self.order_poll_timeout,
                    poll_interval=self.order_poll_interval,
                    retry_attempts=self.retry_attempts,
                    retry_delay=self.retry_delay,
                    logger=self.logger,
                )
                order = final_order or order
                order_record = self._parse_order(order)
            except Exception as exc:
                self.logger.warning(
                    "Could not poll order %s to terminal state (%s); "
                    "proceeding with initial response.",
                    order_id, exc,
                )

        self.completed_orders.append(order_record)

        # Use exchange-reported fills; fall back to requested amount only
        # if the exchange returned no fill data at all.
        fill_price = float(order.get("average") or order.get("price") or current_price)
        filled_amount = float(order.get("filled") or 0.0)
        requested_amount = amount

        if filled_amount <= 0.0:
            self.logger.error(
                "Market BUY for %s reported zero fills (status=%s). "
                "Treating as failed; no position opened.",
                symbol, order.get("status"),
            )
            # Refresh balances anyway so state isn't stale.
            try:
                self.sync_balances()
            except Exception:
                pass
            return None

        if filled_amount + 1e-12 < requested_amount:
            self.logger.warning(
                "Partial fill: requested %.8f, got %.8f (%.2f%%). "
                "Position opened for the filled amount only.",
                requested_amount, filled_amount,
                100.0 * filled_amount / requested_amount,
            )

        # Refresh USDT/BASE balances after the fill. The booking below uses
        # the order itself, so a failed refresh must not stop it.
        try:
            self.sync_balances()
        except Exception as exc:
            self.logger.warning("Balance refresh after the buy failed (booking anyway): %s", exc)

        fee_info = self._order_fee(order)
        notional = filled_amount * fill_price
        slippage = fill_price - current_price

        # Binance deducts the trading fee from the asset you *receive* -
        # for a buy that's the base currency (BTC), unless the account
        # pays fees in BNB. order["filled"] is the gross executed
        # quantity (ccxt's reading of executedQty), not net of that fee,
        # so tracking filled_amount as the position size overstates what
        # we actually hold. That mismatch surfaces later as
        # InsufficientFunds when either the exchange-side protective
        # stop or the bot's own stop-loss/take-profit sell tries to sell
        # the (nonexistent) extra amount - i.e. it can break both
        # safety nets on the same trade. Net the fee out when it was
        # actually charged in the base currency.
        base_currency = symbol.split("/")[0]
        fee_currency = fee_info.get("currency")
        position_amount = filled_amount
        if fee_currency and fee_currency.upper() == base_currency.upper():
            fee_in_base = float(fee_info.get("cost") or 0.0)
            position_amount = max(0.0, filled_amount - fee_in_base)
            if fee_in_base > 0:
                self.logger.info(
                    "Fee charged in %s: netting %.8f off tracked position "
                    "size (filled=%.8f -> position=%.8f)",
                    base_currency, fee_in_base, filled_amount, position_amount,
                )

        if fee_info.get("cost") is None:
            fee = filled_amount * fill_price * self.config.fee_rate   # estimate
        else:
            fee = float(fee_info["cost"])
        self._apply_fill("buy", filled_amount, notional, fee, fee_currency, position_amount)
        # The trade row shows the fee in dollars
        fee_usd = fee * fill_price if (fee_currency or "").upper() == base_currency.upper() else fee

        trade = TradeRecord(
            side="buy",
            price=fill_price,
            amount=filled_amount,
            notional=notional,
            fee=fee_usd,
            slippage=slippage,
            usdt_balance=self.usdt_balance,
            base_balance=self.base_balance,
            timestamp=datetime.now(timezone.utc).isoformat(),
            signal=signal.to_dict() if signal else {},
            order_id=order_record.order_id,
        )

        # Open + persist position using the fee-netted amount, not the
        # gross filled amount - this is what we can actually sell later.
        self._open_long_position(fill_price, position_amount, signal, order_record.order_id)

        self._sync_exchange_protective_stop()

        self.daily_trades += 1
        self.total_trades += 1
        self._log_trade(trade)

        self.logger.info(
            "BUY executed: %.8f @ $%.2f (fee=$%.4f slippage=$%.4f)",
            filled_amount, fill_price, fee_usd, slippage,
        )
        return trade

    def execute_market_sell(
        self,
        amount: float,
        signal: Optional["StrategySignal"] = None,
        exit_reason: str = "signal",
        is_closing_sell: bool = False,
        is_emergency_close: bool = False,
    ) -> Optional[TradeRecord]:
        """
        Execute a market sell order.

        Args:
            amount: Amount of base currency to sell
            signal: Optional strategy signal
            exit_reason: Reason for exit (signal, stop_loss, take_profit, etc.)
            is_closing_sell: True for any sell that reduces/closes an
                existing position — see ``validate_trade``.
            is_emergency_close: True only for the closing sell issued by
                ``trigger_emergency_stop`` — see ``validate_trade``.

        Returns:
            TradeRecord if successful, None otherwise
        """
        symbol = self.config.symbol

        # Get current price for validation
        ticker = self.exchange.fetch_ticker(symbol)
        current_price = float(ticker['bid'])

        # Round amount to exchange precision
        amount = self._full_close_amount(self.round_amount(amount))

        # Validate trade
        is_valid, error_msg = self.validate_trade(
            'sell', amount, current_price,
            is_closing_sell=is_closing_sell,
            is_emergency_close=is_emergency_close,
        )
        if not is_valid:
            self.logger.warning(f"Trade validation failed: {error_msg}")
            self.last_refusal = error_msg
            return None
        
        # DRY_RUN mode - log but don't execute
        if self.mode == TradingMode.DRY_RUN:
            self.logger.info(
                f"[DRY_RUN] Would SELL {amount} {symbol} @ ~${current_price:.2f} "
                f"(reason: {exit_reason})"
            )
            return self._simulate_market_sell(amount, current_price, signal, exit_reason)
        
        # PAPER mode - simulate
        if self.mode == TradingMode.PAPER:
            return self._simulate_market_sell(amount, current_price, signal, exit_reason)
        
        # The exchange's stop may have sold these coins already
        try:
            stopped = self.check_exchange_stop_filled()
        except Exception as exc:
            self.logger.warning("Could not check the exchange stop order: %s", exc)
            stopped = None
        if stopped is not None:
            if self.open_position is None:
                self.logger.info("Position was already sold by the exchange stop; no market sell needed")
                return stopped
            amount = min(amount, self.round_amount(self.open_position.amount))

        # Release coins locked by the resting STOP_LOSS_LIMIT before we
        # submit a market sell for the same asset. If the stop can't be
        # confirmed gone, don't sell: it may still sell the same coins.
        try:
            booked = self._cancel_exchange_protective_stop()
        except StopCancelError as exc:
            self.logger.error("Market SELL not sent: %s", exc)
            self._alert_order_failed("sell", amount, exc)
            return None
        if booked is not None:
            if self.open_position is None:
                self.logger.info("The exchange stop had already sold this position; no market sell needed")
                return booked
            amount = min(amount, self.round_amount(self.open_position.amount))

        # LIVE mode - execute real order
        try:
            self.logger.info(f"Executing MARKET SELL: {amount} {symbol} (reason: {exit_reason})")

            # See execute_market_buy for why: one clientOrderId reused across
            # every retry of this logical sell, so a lost response doesn't
            # cause a duplicate real sell order.
            client_order_id = f"sell{uuid.uuid4().hex[:24]}"
            order = self._place_order(
                self.exchange.create_market_sell_order, "sell", amount, client_order_id,
            )

        except _PERMANENT_CCXT_ERRORS as exc:
            self.logger.error("Market SELL rejected by exchange: %s", exc)
            self._alert_order_failed("sell", amount, exc)
            self._rearm_stop_after_failed_sell()
            return None
        except OrderStateUnknown as e:
            # Don't put the stop back: if the sell went through, a new stop
            # would sit on another pot's coins
            self.logger.critical("Market SELL: %s", e)
            self._alert_order_unknown("sell", amount, e)
            self.flag_needs_check(f"a sell may or may not have gone through ({str(e)[:120]})")
            raise
        except Exception as e:
            self.logger.error(f"Market sell failed: {e}", exc_info=True)
            self._alert_order_failed("sell", amount, e)
            self._rearm_stop_after_failed_sell()
            raise

        # The exchange accepted the order: from here on the coins are sold.
        return self._book_sell(order, amount, current_price, signal, exit_reason)

    def _rearm_stop_after_failed_sell(self) -> None:
        """The sell cancelled the exchange stop first; put it back."""
        if self.open_position is None:
            return
        try:
            self._sync_exchange_protective_stop()
        except Exception as exc:
            self.logger.warning("Could not re-arm the exchange stop after a failed sell: %s", exc)

    def _book_sell(self, order, amount, current_price, signal, exit_reason) -> Optional[TradeRecord]:
        """Book a sell the exchange accepted. The coins are already sold when
        this runs, so a failure stops this trader until a person checks it
        (otherwise the next check would sell the same coins again, out of
        another pot's BTC)."""
        try:
            return self._book_sell_unchecked(order, amount, current_price, signal, exit_reason)
        except Exception as exc:
            self.logger.critical(
                "SELL order %s went through on the exchange but could not be recorded: %s",
                order.get("id") if isinstance(order, dict) else None, exc, exc_info=True,
            )
            try:
                from notify import send_notification
                who = f"{self.pot} pot" if getattr(self, "pot", None) else "the bot"
                send_notification(
                    "Sell went through but not recorded",
                    f"Order {order.get('id') if isinstance(order, dict) else '?'} for {who} sold "
                    f"{self.config.symbol} on the exchange, but the bot could not record it ({exc}). "
                    f"That pot has stopped trading until you check it.",
                    severity="critical",
                )
            except Exception:
                pass
            self.flag_needs_check(
                f"sell order {order.get('id') if isinstance(order, dict) else '?'} went through but wasn't recorded"
            )
            raise

    def _book_sell_unchecked(self, order, amount, current_price, signal, exit_reason):
        symbol = self.config.symbol
        order_record = self._parse_order(order)

        # Poll until the order is terminal so we use real fill data.
        order_id = order_record.order_id
        if order_id:
            try:
                final_order = _wait_for_order_terminal(
                    self.exchange, order_id, symbol,
                    timeout_seconds=self.order_poll_timeout,
                    poll_interval=self.order_poll_interval,
                    retry_attempts=self.retry_attempts,
                    retry_delay=self.retry_delay,
                    logger=self.logger,
                )
                order = final_order or order
                order_record = self._parse_order(order)
            except Exception as exc:
                self.logger.warning(
                    "Could not poll sell order %s to terminal state (%s); "
                    "proceeding with initial response.",
                    order_id, exc,
                )

        self.completed_orders.append(order_record)

        fill_price = float(order.get("average") or order.get("price") or current_price)
        filled_amount = float(order.get("filled") or 0.0)
        if filled_amount <= 0.0:
            self.logger.error(
                "Market SELL for %s reported zero fills (status=%s). "
                "Position state preserved; investigate before retrying.",
                symbol, order.get("status"),
            )
            self._rearm_stop_after_failed_sell()  # the sell cancelled it first
            return None
        if filled_amount + 1e-12 < amount:
            self.logger.warning(
                "Partial sell: requested %.8f, got %.8f (%.2f%%). "
                "Open position will be reduced by the filled amount only.",
                amount, filled_amount, 100.0 * filled_amount / amount,
            )

        fee_info = self._order_fee(order)
        fee = float(fee_info["cost"]) if fee_info.get("cost") is not None \
            else filled_amount * fill_price * self.config.fee_rate

        notional = filled_amount * fill_price
        slippage = current_price - fill_price

        # Realised P&L on *this fill*'s cost basis only.
        pnl = None
        if self.open_position and self.open_position.side == "long":
            cost_basis = self.open_position.entry_price * filled_amount
            exit_value = filled_amount * fill_price
            pnl = exit_value - cost_basis - fee
            self.total_pnl += pnl
            self.daily_pnl += pnl
            if pnl > 0:
                self.winning_trades += 1

        # Balances for logging reflect the exchange state post-fill. The
        # booking uses the order itself, so a failed refresh must not stop it.
        try:
            self.sync_balances()
        except Exception as exc:
            self.logger.warning("Balance refresh after the sell failed (booking anyway): %s", exc)
        self._apply_fill(
            "sell", filled_amount, notional, fee, fee_info.get("currency"), filled_amount,
        )

        trade = TradeRecord(
            side="sell",
            price=fill_price,
            amount=filled_amount,
            notional=notional,
            fee=fee,
            slippage=slippage,
            usdt_balance=self.usdt_balance,
            base_balance=self.base_balance,
            timestamp=datetime.now(timezone.utc).isoformat(),
            signal=signal.to_dict() if signal else {},
            exit_reason=exit_reason,
            pnl=pnl,
            order_id=order_record.order_id,
        )

        pos = self.open_position
        # A leftover too small to sell (sells round down to the exchange's
        # precision, and the buy fee came out of the coins) still counts
        # as closed - otherwise the position stays "open" on dust forever.
        is_full_exit = (
            pos is None
            or filled_amount + 1e-10 >= pos.amount
            or self._is_dust(pos.amount - filled_amount, fill_price)
        )

        if is_full_exit:
            self._close_position_in_db(fill_price, exit_reason, pnl)
            self.open_position = None
        else:
            if pos:
                pos.amount -= filled_amount
                pos.amount = self.round_amount(max(pos.amount, 0.0))
            self._update_open_position_in_db()
            self._sync_exchange_protective_stop()

        self.daily_trades += 1
        self.total_trades += 1
        self._log_trade(trade)

        pnl_for_log = pnl if pnl is not None else 0.0
        self.logger.info(
            "SELL executed: %.8f @ $%.2f (fee=$%.4f P&L=$%.2f reason=%s)",
            filled_amount, fill_price, fee, pnl_for_log, exit_reason,
        )
        return trade


    def _full_close_amount(self, amount: float) -> float:
        """How much a sell that closes the position should sell. A money pot
        also sells the leftover BTC from earlier trades (see pots.py)."""
        return amount

    def _is_dust(self, amount: float, price: float) -> bool:
        """True when an amount is below what the exchange would let us sell."""
        try:
            return amount < self.get_min_order_size() or amount * price < self.get_min_notional()
        except Exception:
            return amount <= 0

    def _apply_fill(
        self,
        side: str,
        filled_amount: float,
        notional: float,
        fee: float,
        fee_currency: Optional[str],
        position_amount: float,
    ) -> None:
        """Book a real fill into our balances.

        Nothing to do here: sync_balances() just read them from the exchange.
        A money pot (pots.py) keeps its own share of the account and books
        each fill itself.
        """

    # =========================================================================
    # Order Status & Tracking
    # =========================================================================
    
    def _order_fee(self, order: Dict) -> Dict:
        """The fee charged for an order as {"cost", "currency"}, or {} if
        unknown. Binance.US often leaves the order's own fee empty; the
        order's fills (its trades) carry it, so read those."""
        fee = order.get("fee") or {}
        if fee.get("cost") is not None:
            return fee
        fees = [f for f in (order.get("fees") or []) if f and f.get("cost") is not None]
        if not fees:
            trades = order.get("trades") or []
            if not trades and order.get("id"):
                try:
                    trades = self.exchange.fetch_my_trades(
                        self.config.symbol, params={"orderId": order["id"]},
                    ) or []
                except Exception as exc:
                    self.logger.warning("Could not read fills of order %s: %s", order.get("id"), exc)
                    trades = []
            fees = [t["fee"] for t in trades if t.get("fee") and t["fee"].get("cost") is not None]
        if not fees:
            return {}
        base, quote = (c.upper() for c in self.config.symbol.split("/"))
        totals: Dict[str, float] = {}
        for f in fees:
            cur = (f.get("currency") or quote).upper()
            totals[cur] = totals.get(cur, 0.0) + float(f["cost"])
        if len(totals) == 1:
            cur, cost = next(iter(totals.items()))
            return {"cost": cost, "currency": cur}
        # Mixed currencies (rare): count it all in dollars
        price = float(order.get("average") or order.get("price") or 0)
        return {"cost": totals.get(quote, 0.0) + totals.get(base, 0.0) * price, "currency": quote}

    def _parse_order(self, order: Dict) -> OrderRecord:
        """Parse CCXT order response into OrderRecord"""
        fee_info = order.get('fee') or {}

        def num(value, default=0.0):
            try:
                return float(value) if value is not None else default
            except (TypeError, ValueError):
                return default

        return OrderRecord(
            order_id=str(order.get('id', '')),
            client_order_id=order.get('clientOrderId'),
            symbol=order.get('symbol', self.config.symbol),
            side=order.get('side', ''),
            order_type=order.get('type', 'market'),
            amount=num(order.get('amount')),
            price=float(order.get('price', 0)) if order.get('price') else None,
            filled=num(order.get('filled')),
            remaining=num(order.get('remaining')),
            status=order.get('status', 'unknown'),
            timestamp=order.get('datetime') or datetime.now(timezone.utc).isoformat(),
            fee=num(fee_info.get('cost'), None),
            fee_currency=fee_info.get('currency'),
            average_price=float(order.get('average', 0)) if order.get('average') else None,
            trades=order.get('trades'),
        )
    
    def get_order_status(self, order_id: str) -> Optional[OrderRecord]:
        """
        Get status of an order.
        
        Args:
            order_id: Exchange order ID
            
        Returns:
            OrderRecord with current status
        """
        try:
            order = self.exchange.fetch_order(order_id, self.config.symbol)
            return self._parse_order(order)
        except Exception as e:
            self.logger.error(f"Failed to fetch order {order_id}: {e}")
            return None
    
    def cancel_order(self, order_id: str) -> bool:
        """
        Cancel a pending order.
        
        Args:
            order_id: Exchange order ID
            
        Returns:
            True if cancelled successfully
        """
        try:
            self.exchange.cancel_order(order_id, self.config.symbol)
            self.logger.info(f"Order {order_id} cancelled")
            
            # Update pending orders
            if order_id in self.pending_orders:
                self.pending_orders[order_id].status = OrderStatus.CANCELED.value
            
            return True
        except Exception as e:
            self.logger.error(f"Failed to cancel order {order_id}: {e}")
            return False
    
    # =========================================================================
    # Position Management
    # =========================================================================
    
    def _open_long_position(
        self,
        entry_price: float,
        amount: float,
        signal: Optional["StrategySignal"],
        order_id: Optional[str] = None,
    ):
        """Open a new long position and persist it to the DB."""
        # float() on entry_price/amount/signal.stop_loss/take_profit: these
        # may be numpy scalars from pandas-derived strategy math. A later bool
        # comparison on any of them (a stop-trigger check, a dashboard flag)
        # would otherwise raise "numpy.bool_ is not JSON serializable" - the
        # same bug class already fixed in paper_trader.py's _buy/_sell. This
        # is the real-money instance of that gap (paper_trader casts at its
        # equivalent boundary; this one didn't).
        entry_price = float(entry_price)
        amount = float(amount)
        stop_loss = float(signal.stop_loss) if signal and signal.stop_loss > 0 else entry_price * (1 - self.config.stop_loss_pct)
        take_profit = float(signal.take_profit) if signal and signal.take_profit > 0 else entry_price * (1 + self.config.take_profit_pct)
        trailing_stop = entry_price * (1 - self.config.trailing_stop_pct)

        self.open_position = LivePosition(
            side="long",
            entry_price=entry_price,
            amount=amount,
            entry_time=datetime.now(timezone.utc).isoformat(),
            stop_loss=stop_loss,
            take_profit=take_profit,
            trailing_stop=trailing_stop,
            initial_trailing_stop_pct=self.config.trailing_stop_pct,
            entry_order_id=order_id,
            highest_price=entry_price,
        )

        # Persist immediately so a crash between buy fill and the next
        # update_position() call does not lose SL/TP/trailing-stop levels.
        self._save_position_to_db(self.open_position)

        self.logger.info(
            "Position opened: LONG %.8f @ $%.2f | SL=$%.2f TP=$%.2f trailing=$%.2f db_id=%s",
            amount, entry_price, stop_loss, take_profit, trailing_stop,
            self.db_position_id,
        )

    def _place_order(self, create_fn, side: str, amount: float, client_order_id: str) -> Dict:
        """Send a market order, safely.

        A network error or timeout doesn't say whether the order reached the
        exchange. Sending it again blindly could buy or sell twice (Binance
        only rejects a repeated client order id while the first order is
        still open, and a market order is done at once). So after such an
        error, ask the exchange about this client order id first: book it if
        it went through, try again only if it didn't. Raises
        OrderStateUnknown when the exchange can't tell us.
        """
        symbol = self.config.symbol
        attempts = max(1, int(self.retry_attempts or 1))
        delay = float(self.retry_delay or 0.0)
        last_exc = None
        for attempt in range(1, attempts + 1):
            try:
                return create_fn(symbol=symbol, amount=amount,
                                 params={"newClientOrderId": client_order_id})
            except _PERMANENT_CCXT_ERRORS:
                raise
            # BadResponse: Binance -1006 "execution status unknown" - the
            # order may have gone through, same as a timeout
            except _TRANSIENT_CCXT_ERRORS + (ccxt.BadResponse,) as exc:
                if _permanent_by_code(exc):  # e.g. -2015: the key can't trade
                    raise ccxt.PermissionDenied(str(exc)) from exc
                last_exc = exc
                self.logger.warning("%s order attempt %d/%d got no clear answer: %s",
                                    side.upper(), attempt, attempts, exc)
                found = self._find_lost_order(client_order_id, side)
                if found == {}:
                    # "No such order" right away can mean it's still queued:
                    # look again before sending it a second time
                    time.sleep(LOST_ORDER_RECHECK_SECONDS)
                    found = self._find_lost_order(client_order_id, side)
                if found:
                    self.logger.warning("The %s did go through (order %s)", side, found.get("id"))
                    return found
                if found is None:
                    raise OrderStateUnknown(
                        f"no clear answer ({exc}) and the exchange couldn't say whether "
                        f"order {client_order_id} went through"
                    ) from exc
                if attempt < attempts and delay:
                    time.sleep(delay * (2 ** (attempt - 1)))
        self.logger.error("%s order failed after %d attempts: %s", side.upper(), attempts, last_exc)
        raise last_exc

    def _find_lost_order(self, client_order_id: str, side: str):
        """After an unclear error placing an order: did it reach the exchange?

        Returns the order when it did (it filled or is filling), {} when the
        exchange says there is no such order or it ended with nothing filled,
        and None when we can't find out.
        """
        try:
            order = _retry_call(
                self.exchange.fetch_order, None, self.config.symbol,
                {"origClientOrderId": client_order_id},
                attempts=self.retry_attempts, delay=self.retry_delay,
                logger=self.logger, description=f"fetch_order({side} {client_order_id})",
            )
        except ccxt.OrderNotFound:
            return {}
        except Exception as exc:
            self.logger.error("Could not find out whether the %s went through: %s", side, exc)
            return None
        if not isinstance(order, dict) or not order:
            return None
        filled = float(order.get("filled") or 0.0)
        if filled > 0 or order.get("status") not in _TERMINAL_ORDER_STATUSES:
            return order
        return {}

    def _alert_order_unknown(self, side: str, amount: float, exc: Exception) -> None:
        """We can't tell whether a real order went through."""
        who = f"{self.pot} pot" if getattr(self, "pot", None) else "the bot"
        try:
            from notify import send_notification
            send_notification(
                f"🚨 Not sure a {side} went through",
                f"A real {side.upper()} of {amount:.8f} {self.config.symbol} for {who} got no clear "
                f"answer from the exchange ({str(exc)[:200]}). It may or may not have filled. "
                f"That pot has stopped trading until you check the account and clear it on the dashboard.",
                severity="critical",
            )
        except Exception:
            pass

    def _alert_order_failed(self, side: str, amount: float, exc: Exception) -> None:
        """Telegram alert when a real order is rejected or fails. The same
        failure alerts at most every few hours (the bot retries hourly)."""
        text = str(exc)
        now = time.monotonic()
        sent = getattr(self, "_order_alerts", None)
        if sent is None:
            sent = self._order_alerts = {}
        key = (side, text[:200])
        if key in sent and now - sent[key] < _ORDER_ALERT_REPEAT_SECONDS:
            return
        sent[key] = now
        who = f"{self.pot} pot" if self.pot else "the bot"
        body = (
            f"A real {side.upper()} of {amount:.8f} {self.config.symbol} for {who} "
            f"did not go through: {text[:300]}"
        )
        if _permanent_by_code(exc):
            body += (
                " Most likely the API key isn't allowed to trade: on Binance.US go to "
                "Profile → API Management → edit the key → enable Spot Trading "
                "(keep withdrawals off). The bot tries again at every hourly check."
            )
        else:
            body += " The bot will try again at its next check."
        try:
            from notify import send_notification

            send_notification(f"🚨 Real {side} order failed", body, severity="critical")
        except Exception:
            pass

    def _alert_protective_exit_failed(self, exit_reason: str, price: float) -> None:
        """
        A stop-loss/take-profit/trailing-stop/signal exit was rejected by
        validate_trade (e.g. insufficient balance) and the position remains
        open. This should be rare now that closing sells bypass the
        entry-side risk gates, but it's exactly the moment an operator needs
        to know about, so alert loudly instead of leaving it as a WARNING
        buried in the log.
        """
        self.logger.critical(
            "Protective exit (%s) FAILED at $%.2f — position remains open. "
            "Manual intervention required.",
            exit_reason, price,
        )
        try:
            from notify import send_notification

            send_notification(
                f"🚨 Protective exit failed ({exit_reason})",
                f"{self.config.symbol}: attempted {exit_reason} exit at "
                f"${price:.2f} but the sell was rejected. Position remains "
                f"open — manual intervention required.",
                severity="critical",
            )
        except Exception:
            pass

    def update_position(self, current_price: float) -> Optional[TradeRecord]:
        """
        Update the open position and check for exit conditions.

        When the trailing stop ratchets up we also persist the new level so
        a restart resumes from the protected high-water mark instead of
        rolling back to the original entry-based level.
        """
        if not self.open_position:
            return None

        # The pot manager may have just checked the stop for this candle
        if getattr(self, "_stop_checked_this_candle", False):
            self._stop_checked_this_candle = False
            stopped = None
        else:
            try:
                stopped = self.check_exchange_stop_filled()
            except Exception as exc:
                self.logger.warning("Could not check the exchange stop order: %s", exc)
                stopped = None
        if stopped is not None and self.open_position is None:
            return stopped

        pos = self.open_position
        exit_reason = None
        ratcheted = False

        if pos.side == "long":
            if self.config.use_trailing_stop:
                if current_price > pos.highest_price:
                    pos.highest_price = current_price
                    new_trailing = current_price * (1 - pos.initial_trailing_stop_pct)
                    if new_trailing > pos.trailing_stop:
                        pos.trailing_stop = new_trailing
                        ratcheted = True
                        self.logger.debug(
                            "Trailing stop ratcheted to $%.2f (high $%.2f)",
                            pos.trailing_stop, pos.highest_price,
                        )

            if current_price <= pos.stop_loss:
                exit_reason = "stop_loss"
            elif pos.take_profit > 0 and current_price >= pos.take_profit:  # 0 = no target saved
                exit_reason = "take_profit"
            elif self.config.use_trailing_stop and current_price <= pos.trailing_stop:
                exit_reason = "trailing_stop"

        if ratcheted and not exit_reason:
            self._update_open_position_in_db()
            if getattr(self.config, "exchange_stop_update_on_trailing", True):
                self._sync_exchange_protective_stop()

        if exit_reason:
            self.logger.info("Exit triggered: %s at $%.2f", exit_reason, current_price)
            trade = self.execute_market_sell(
                amount=pos.amount,
                signal=None,
                exit_reason=exit_reason,
                is_closing_sell=True,
            )
            if trade is None:
                self._alert_protective_exit_failed(exit_reason, current_price)
            return trade

        return None
    
    # =========================================================================
    # Signal Handling
    # =========================================================================
    
    def handle_signal(
        self,
        signal: "StrategySignal",
        order_pct: Optional[float] = None,
    ) -> Optional[TradeRecord]:
        """
        Handle a trading signal.
        
        Args:
            signal: Strategy signal
            order_pct: Position size override (uses signal.position_size if None)
            
        Returns:
            TradeRecord if trade executed, None otherwise
        """
        # Use dynamic position size from signal. float(): signal.position_size
        # can be a numpy scalar from pandas-derived sizing math; round_amount()
        # downstream launders the final order amount back to plain float via
        # Decimal(str(...)), but there's no reason to let a numpy type sit in
        # intermediate state (order_pct/notional) any longer than it has to.
        if order_pct is None and signal.position_size > 0:
            order_pct = float(signal.position_size)
        elif order_pct is None:
            order_pct = self.config.order_pct

        # Defense-in-depth clamp to the configured position-size caps.
        # Each strategy already clamps its own position_size output to its
        # own min/max_position_size before returning a signal, but that's
        # the only place this was enforced - live_trader.py itself never
        # re-checked it, and a weighted-average aggregate across strategies
        # with different configured bounds, a manual order_pct override, or
        # a bug in a future strategy could all bypass that single layer with
        # no backstop here. max_position_risk_pct (risk-based position
        # sizing from stop distance) is a separate, not-yet-implemented
        # sizing methodology - this clamp doesn't attempt that, it only
        # enforces the existing flat min/max percentage caps.
        order_pct = max(self.config.min_position_size, min(self.config.max_position_size, order_pct))

        # Check for position exit on opposite signal
        if self.open_position:
            if (self.open_position.side == 'long' and signal.direction == 'bearish'):
                self.logger.info("Closing long position on bearish signal")
                trade = self.execute_market_sell(
                    amount=self.open_position.amount,
                    signal=signal,
                    exit_reason="signal",
                    is_closing_sell=True,
                )
                if trade is None:
                    self._alert_protective_exit_failed("signal", signal.price)
                return trade

        # Open new position
        if signal.direction == 'bullish' and not self.open_position:
            # Calculate buy amount
            available = self.get_available_usdt()
            notional = available * order_pct
            amount = notional / signal.price

            return self.execute_market_buy(amount=amount, signal=signal)

        elif signal.direction == 'bearish' and self.open_position:
            return self.execute_market_sell(
                amount=self.open_position.amount,
                signal=signal,
                is_closing_sell=True,
                exit_reason="signal",
            )
        
        return None
    
    # =========================================================================
    # Simulation Methods (for PAPER and DRY_RUN modes)
    # =========================================================================
    
    def _simulate_market_buy(
        self,
        amount: float,
        price: float,
        signal: Optional["StrategySignal"],
    ) -> TradeRecord:
        """Simulate a market buy (for paper trading)"""
        fill_price = price * (1 + self.config.slippage)
        notional = amount * fill_price
        fee = notional * self.config.fee_rate
        
        self.usdt_balance -= (notional + fee)
        self.base_balance += amount
        
        trade = TradeRecord(
            side='buy',
            price=fill_price,
            amount=amount,
            notional=notional,
            fee=fee,
            slippage=fill_price - price,
            usdt_balance=self.usdt_balance,
            base_balance=self.base_balance,
            timestamp=datetime.now(timezone.utc).isoformat(),
            signal=signal.to_dict() if signal else {},
        )
        
        self._open_long_position(fill_price, amount, signal)
        self.daily_trades += 1
        self.total_trades += 1
        self._log_trade(trade)
        
        return trade
    
    def _simulate_market_sell(
        self,
        amount: float,
        price: float,
        signal: Optional["StrategySignal"],
        exit_reason: str = "signal",
    ) -> TradeRecord:
        """Simulate a market sell (for paper trading)"""
        fill_price = price * (1 - self.config.slippage)
        notional = amount * fill_price
        fee = notional * self.config.fee_rate
        
        # Calculate P&L
        pnl = None
        if self.open_position and self.open_position.side == "long":
            entry_cost = self.open_position.amount * self.open_position.entry_price
            pnl = (notional - fee) - entry_cost
            self.total_pnl += pnl
            self.daily_pnl += pnl
            if pnl > 0:
                self.winning_trades += 1

        self.base_balance -= amount
        self.usdt_balance += (notional - fee)

        trade = TradeRecord(
            side="sell",
            price=fill_price,
            amount=amount,
            notional=notional,
            fee=fee,
            slippage=price - fill_price,
            usdt_balance=self.usdt_balance,
            base_balance=self.base_balance,
            timestamp=datetime.now(timezone.utc).isoformat(),
            signal=signal.to_dict() if signal else {},
            exit_reason=exit_reason,
            pnl=pnl,
        )

        # Mark the open DB row as closed before clearing the in-memory ref.
        self._close_position_in_db(fill_price, exit_reason, pnl)
        self.open_position = None
        self.daily_trades += 1
        self.total_trades += 1
        self._log_trade(trade)

        return trade
    
    # =========================================================================
    # Logging & Persistence
    # =========================================================================
    
    def _log_trade(self, trade: TradeRecord):
        """Log trade to database and file"""
        pnl_str = f" | P&L: ${trade.pnl:.2f}" if trade.pnl is not None else ""
        exit_str = f" | Exit: {trade.exit_reason}" if trade.exit_reason else ""
        mode_str = f"[{self.mode.value.upper()}]"
        
        self.logger.info(
            f"{mode_str} Trade: {trade.side.upper()} {trade.amount:.8f} @ ${trade.price:.2f} "
            f"| USDT: ${trade.usdt_balance:.2f}{pnl_str}{exit_str}"
        )
        
        # Save to database if available
        if self.db_manager:
            try:
                trade_data = {
                    "timestamp": datetime.fromisoformat(trade.timestamp.replace('Z', '+00:00')),
                    "side": trade.side,
                    "price": trade.price,
                    "amount": trade.amount,
                    "notional": trade.notional,
                    "fee": trade.fee,
                    "slippage": trade.slippage,
                    "usdt_balance": trade.usdt_balance,
                    "base_balance": trade.base_balance,
                    "exit_reason": trade.exit_reason,
                    "pnl": trade.pnl,
                    "pot": self.pot,
                }
                
                if trade.signal:
                    trade_data.update({
                        "signal_direction": trade.signal.get("direction"),
                        "signal_price": trade.signal.get("price"),
                        "stop_loss": trade.signal.get("stop_loss"),
                        "take_profit": trade.signal.get("take_profit"),
                        "position_size": trade.signal.get("position_size"),
                        "strategy_name": trade.signal.get("strategy_name"),
                        "signal_confidence": trade.signal.get("confidence"),
                    })
                
                self.db_manager.add_trade(trade_data)
            except Exception as e:
                self.logger.error(f"Failed to save trade to database: {e}")
    
    # =========================================================================
    # Safety Controls
    # =========================================================================
    
    def enable_trading(self):
        """Enable trading"""
        self.trading_enabled = True
        self._save_flag(self._DISABLED_KEY, False, "trading disabled")
        self.logger.info("Trading ENABLED")
    
    def disable_trading(self):
        """Disable trading"""
        self.trading_enabled = False
        self._save_flag(self._DISABLED_KEY, True, "trading disabled")
        self.logger.warning("Trading DISABLED")
    
    def trigger_emergency_stop(self, close_positions: bool = True):
        """
        Trigger emergency stop.
        
        Args:
            close_positions: Whether to close all open positions
        """
        self.emergency_stop = True
        self.trading_enabled = False
        self._save_flag(self._EMERGENCY_KEY, True, "emergency stop")
        self._save_flag(self._DISABLED_KEY, True, "trading disabled")
        self.logger.critical("🚨 EMERGENCY STOP TRIGGERED 🚨")

        try:
            from notify import send_notification
            pos_info = (
                f" Open position: {self.open_position.amount} {self.config.symbol} will be closed."
                if close_positions and self.open_position else ""
            )
            send_notification(
                "🚨 Emergency stop triggered",
                f"All trading halted on {self.config.symbol}.{pos_info} Manual reset required.",
                severity="critical",
            )
        except Exception:
            pass

        if close_positions and self.open_position:
            self.logger.info("Closing all positions...")
            try:
                trade = self.execute_market_sell(
                    amount=self.open_position.amount,
                    signal=None,
                    exit_reason="emergency_stop",
                    is_emergency_close=True,
                )
                if trade is None:
                    self.logger.critical(
                        "Emergency stop: position close FAILED — manual "
                        "intervention required. The exchange-side protective "
                        "stop (if armed) is the only remaining defence."
                    )
                    try:
                        from notify import send_notification

                        send_notification(
                            "🚨 Emergency stop: close FAILED",
                            f"Could not close open position on {self.config.symbol} "
                            f"during emergency stop. Manual intervention required.",
                            severity="critical",
                        )
                    except Exception:
                        pass
            except Exception as e:
                self.logger.error(f"Failed to close position during emergency: {e}")
    
    def reset_emergency_stop(self):
        """Reset emergency stop (manual intervention required)"""
        self.emergency_stop = False
        self._save_flag(self._EMERGENCY_KEY, False, "emergency stop")
        self.logger.warning("Emergency stop RESET - trading still disabled until manually enabled")
    
    # =========================================================================
    # Statistics
    # =========================================================================
    
    def get_stats(self) -> Dict:
        """Get trading statistics"""
        win_rate = (self.winning_trades / self.total_trades * 100) if self.total_trades > 0 else 0
        
        return {
            "mode": self.mode.value,
            "total_trades": self.total_trades,
            "winning_trades": self.winning_trades,
            "losing_trades": self.total_trades - self.winning_trades,
            "win_rate": win_rate,
            "total_pnl": self.total_pnl,
            "daily_trades": self.daily_trades,
            "daily_pnl": self.daily_pnl,
            "trading_enabled": self.trading_enabled,
            "emergency_stop": self.emergency_stop,
            "has_position": self.open_position is not None,
        }
