import logging
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from almanak.framework.intents import Intent
from almanak.framework.market import MarketSnapshot
from almanak.framework.strategies import IntentStrategy, almanak_strategy

logger = logging.getLogger(__name__)


def _to_decimal(value: Any, default: Decimal = Decimal("0")) -> Decimal:
    if value is None:
        return default
    try:
        return Decimal(str(value))
    except ArithmeticError:
        return default


def _safe(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, datetime | date):
        return v.isoformat()
    if isinstance(v, Enum):
        return getattr(v, "value", str(v))
    return v


@almanak_strategy(
    name="cake_bnb_ema_crossover_swap_only",
    description="CAKE/BNB 5m EMA crossover swap-only strategy on PancakeSwap V3",
    version="1.0.0",
    author="Generated",
    tags=["ema", "crossover", "swap", "pancakeswap_v3"],
    supported_chains=["bsc"],
    supported_protocols=["pancakeswap_v3"],
    intent_types=["SWAP", "HOLD"],
    default_chain="bsc",
    quote_asset="USD",
)
class CakeBnbEmaCrossoverSwapOnlyStrategy(IntentStrategy):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.protocol = str(self.get_config("protocol", "pancakeswap_v3"))
        self.base_token = str(self.get_config("base_token", "CAKE"))
        self.quote_token = str(self.get_config("quote_token", "BNB"))

        self.timeframe = str(self.get_config("timeframe", "5m"))
        self.fast_ema_period = int(self.get_config("fast_ema_period", 5))
        self.slow_ema_period = int(self.get_config("slow_ema_period", 10))
        self.equal_ema_action = str(self.get_config("equal_ema_action", "hold")).lower()

        self.buy_quote_balance_pct = _to_decimal(self.get_config("buy_quote_balance_pct", "0.95"))
        self.quote_buffer_pct = _to_decimal(self.get_config("quote_buffer_pct", "0.05"))
        self.sell_base_balance_pct = _to_decimal(self.get_config("sell_base_balance_pct", "1.0"))

        self.cooldown_confirmed_candles = int(self.get_config("cooldown_confirmed_candles", 1))
        self.max_slippage_bps = int(self.get_config("max_slippage_bps", 50))
        self.max_price_impact_bps = int(self.get_config("max_price_impact_bps", 50))
        self.min_quote_trade_pct_of_balance = _to_decimal(
            self.get_config("min_quote_trade_pct_of_balance", "0.01")
        )
        self.min_base_trade_pct_of_balance = _to_decimal(
            self.get_config("min_base_trade_pct_of_balance", "0.01")
        )
        self.dust_balance_pct = _to_decimal(self.get_config("dust_balance_pct", "0.001"))

        self.force_action = str(self.get_config("force_action", "") or "").strip().lower()

        self._startup_armed = False
        self._last_relation: str | None = None
        self._last_processed_candle_id: int | None = None
        self._cooldown_until_candle_id: int | None = None
        self._active_side: str | None = None
        self._last_action_side: str | None = None

        self._swap_count_total = 0
        self._buy_count = 0
        self._sell_count = 0
        self._completed_cycles = 0
        self._realized_pnl_bnb_total = Decimal("0")
        self._last_realized_pnl_bnb = Decimal("0")

        self._last_entry_price: Decimal | None = None
        self._last_exit_price: Decimal | None = None
        self._last_entry_ema_fast: Decimal | None = None
        self._last_entry_ema_slow: Decimal | None = None
        self._last_exit_ema_fast: Decimal | None = None
        self._last_exit_ema_slow: Decimal | None = None
        self._last_fee_estimate_quote = Decimal("0")
        self._last_slippage_estimate_quote = Decimal("0")

        self._open_cycle: dict[str, Any] | None = None
        self._pending_execution: dict[str, Any] | None = None

    def decide(self, market: MarketSnapshot) -> Intent:
        if self.force_action:
            return self._forced_intent(market)

        current_candle_id = self._candle_id(getattr(market, "timestamp", None))
        if self._last_processed_candle_id == current_candle_id:
            return Intent.hold(reason="Current 5m candle already processed")

        try:
            quote_balance = market.balance(self.quote_token)
            base_balance = market.balance(self.base_token)
            fast_ema = market.ema(self.base_token, period=self.fast_ema_period, timeframe=self.timeframe)
            slow_ema = market.ema(self.base_token, period=self.slow_ema_period, timeframe=self.timeframe)
        except ValueError as exc:
            self._last_processed_candle_id = current_candle_id
            return Intent.hold(reason=f"Market data unavailable: {exc}")

        if self._active_side is None:
            self._active_side = self._determine_active_side(market, quote_balance, base_balance)

        fast_val = _to_decimal(getattr(fast_ema, "value", None))
        slow_val = _to_decimal(getattr(slow_ema, "value", None))
        relation = self._relation(fast_val, slow_val)

        if not self._startup_armed:
            self._startup_armed = True
            self._last_relation = relation
            self._last_processed_candle_id = current_candle_id
            return Intent.hold(reason="Startup initialized; waiting for a new crossover")

        if self._cooldown_until_candle_id is not None and current_candle_id <= self._cooldown_until_candle_id:
            self._last_relation = relation
            self._last_processed_candle_id = current_candle_id
            return Intent.hold(reason="Cooldown active after completed swap")

        if relation == "equal" and self.equal_ema_action == "hold":
            self._last_relation = relation
            self._last_processed_candle_id = current_candle_id
            return Intent.hold(reason="EMA values equal; hold")

        previous_relation = self._last_relation
        cross_up = previous_relation in {"below", "equal"} and relation == "above"
        cross_down = previous_relation in {"above", "equal"} and relation == "below"

        if cross_up and self._active_side == self.quote_token:
            quote_amount = _to_decimal(getattr(quote_balance, "balance", None))
            trade_amount = quote_amount * self.buy_quote_balance_pct
            if quote_amount <= Decimal("0") or trade_amount <= Decimal("0"):
                self._last_relation = relation
                self._last_processed_candle_id = current_candle_id
                return Intent.hold(reason="No BNB available for crossover buy")
            if quote_amount > Decimal("0") and (trade_amount / quote_amount) < self.min_quote_trade_pct_of_balance:
                self._last_relation = relation
                self._last_processed_candle_id = current_candle_id
                return Intent.hold(reason="Buy size below minimum quote trade threshold")

            entry_price = self._safe_price(market, self.base_token)
            self._pending_execution = {
                "side": "buy",
                "entry_price": entry_price,
                "entry_fast": fast_val,
                "entry_slow": slow_val,
                "bnb_spent_estimate": trade_amount,
                "candle_id": current_candle_id,
            }
            self._last_relation = relation
            self._last_processed_candle_id = current_candle_id
            self._last_action_side = "buy"
            return Intent.swap(
                from_token=self.quote_token,
                to_token=self.base_token,
                amount=trade_amount,
                max_slippage=self._slippage_decimal,
                max_price_impact=self._price_impact_decimal,
                protocol=self.protocol,
            )

        if cross_down and self._active_side == self.base_token:
            base_amount = _to_decimal(getattr(base_balance, "balance", None))
            trade_amount = base_amount * self.sell_base_balance_pct
            if base_amount <= Decimal("0") or trade_amount <= Decimal("0"):
                self._last_relation = relation
                self._last_processed_candle_id = current_candle_id
                return Intent.hold(reason="No CAKE available for crossover sell")
            if base_amount > Decimal("0") and (trade_amount / base_amount) < self.min_base_trade_pct_of_balance:
                self._last_relation = relation
                self._last_processed_candle_id = current_candle_id
                return Intent.hold(reason="Sell size below minimum base trade threshold")

            exit_price = self._safe_price(market, self.base_token)
            self._pending_execution = {
                "side": "sell",
                "exit_price": exit_price,
                "exit_fast": fast_val,
                "exit_slow": slow_val,
                "base_amount_estimate": trade_amount,
                "bnb_out_estimate": trade_amount * exit_price if exit_price is not None else Decimal("0"),
                "candle_id": current_candle_id,
            }
            self._last_relation = relation
            self._last_processed_candle_id = current_candle_id
            self._last_action_side = "sell"
            return Intent.swap(
                from_token=self.base_token,
                to_token=self.quote_token,
                amount="all",
                max_slippage=self._slippage_decimal,
                max_price_impact=self._price_impact_decimal,
                protocol=self.protocol,
            )

        self._last_relation = relation
        self._last_processed_candle_id = current_candle_id
        if cross_up or cross_down:
            return Intent.hold(reason="Crossover detected but already on target side")
        return Intent.hold(reason="No new crossover on confirmed 5m candle")

    def _forced_intent(self, market: MarketSnapshot) -> Intent:
        if self.force_action == "buy":
            try:
                quote_balance = market.balance(self.quote_token)
            except ValueError as exc:
                return Intent.hold(reason=f"Forced buy unavailable: {exc}")
            quote_amount = _to_decimal(getattr(quote_balance, "balance", None))
            trade_amount = quote_amount * self.buy_quote_balance_pct
            if trade_amount <= Decimal("0"):
                return Intent.hold(reason="Forced buy requested but no BNB balance")
            entry_price = self._safe_price(market, self.base_token)
            candle_id = self._candle_id(getattr(market, "timestamp", None))
            self._pending_execution = {
                "side": "buy",
                "entry_price": entry_price,
                "entry_fast": None,
                "entry_slow": None,
                "bnb_spent_estimate": trade_amount,
                "candle_id": candle_id,
            }
            return Intent.swap(
                from_token=self.quote_token,
                to_token=self.base_token,
                amount=trade_amount,
                max_slippage=self._slippage_decimal,
                max_price_impact=self._price_impact_decimal,
                protocol=self.protocol,
            )

        if self.force_action == "sell":
            try:
                base_balance = market.balance(self.base_token)
            except ValueError as exc:
                return Intent.hold(reason=f"Forced sell unavailable: {exc}")
            base_amount = _to_decimal(getattr(base_balance, "balance", None))
            if base_amount <= Decimal("0"):
                return Intent.hold(reason="Forced sell requested but no CAKE balance")
            exit_price = self._safe_price(market, self.base_token)
            candle_id = self._candle_id(getattr(market, "timestamp", None))
            self._pending_execution = {
                "side": "sell",
                "exit_price": exit_price,
                "exit_fast": None,
                "exit_slow": None,
                "base_amount_estimate": base_amount,
                "bnb_out_estimate": base_amount * exit_price if exit_price is not None else Decimal("0"),
                "candle_id": candle_id,
            }
            return Intent.swap(
                from_token=self.base_token,
                to_token=self.quote_token,
                amount="all",
                max_slippage=self._slippage_decimal,
                max_price_impact=self._price_impact_decimal,
                protocol=self.protocol,
            )

        return Intent.hold(reason=f"Unsupported force_action: {self.force_action}")

    def on_intent_executed(self, intent: Any, success: bool, result: Any) -> None:
        if not success:
            return

        intent_type = getattr(getattr(intent, "intent_type", None), "value", None)
        if intent_type != "SWAP":
            return

        from_token = getattr(intent, "from_token", "")
        to_token = getattr(intent, "to_token", "")
        pending = self._pending_execution or {}

        self._swap_count_total += 1
        if self._last_processed_candle_id is not None:
            self._cooldown_until_candle_id = self._last_processed_candle_id + self.cooldown_confirmed_candles

        self._last_fee_estimate_quote = self._extract_fee_estimate(result)
        self._last_slippage_estimate_quote = self._extract_slippage_estimate(result)

        if from_token == self.quote_token and to_token == self.base_token:
            self._buy_count += 1
            self._active_side = self.base_token
            self._open_cycle = {
                "entry_bnb_spent": _to_decimal(pending.get("bnb_spent_estimate")),
                "entry_price": _to_decimal(pending.get("entry_price"), Decimal("0")),
                "entry_fast": pending.get("entry_fast"),
                "entry_slow": pending.get("entry_slow"),
            }
            self._last_entry_price = _to_decimal(pending.get("entry_price"), Decimal("0"))
            self._last_entry_ema_fast = _to_decimal(pending.get("entry_fast")) if pending.get("entry_fast") is not None else None
            self._last_entry_ema_slow = _to_decimal(pending.get("entry_slow")) if pending.get("entry_slow") is not None else None

        elif from_token == self.base_token and to_token == self.quote_token:
            self._sell_count += 1
            self._active_side = self.quote_token
            self._last_exit_price = _to_decimal(pending.get("exit_price"), Decimal("0"))
            self._last_exit_ema_fast = _to_decimal(pending.get("exit_fast")) if pending.get("exit_fast") is not None else None
            self._last_exit_ema_slow = _to_decimal(pending.get("exit_slow")) if pending.get("exit_slow") is not None else None

            received_bnb = self._extract_bnb_out(result, pending)
            if self._open_cycle:
                spent_bnb = _to_decimal(self._open_cycle.get("entry_bnb_spent"))
                realized = received_bnb - spent_bnb
                self._last_realized_pnl_bnb = realized
                self._realized_pnl_bnb_total += realized
                self._completed_cycles += 1
                self._open_cycle = None

        self._pending_execution = None

    def get_status(self) -> dict[str, Any]:
        return {
            "strategy": self.STRATEGY_NAME,
            "chain": self.chain,
            "wallet": self.wallet_address,
            "state": {
                "active_side": self._active_side,
                "last_relation": self._last_relation,
                "last_processed_candle_id": self._last_processed_candle_id,
                "cooldown_until_candle_id": self._cooldown_until_candle_id,
                "startup_armed": self._startup_armed,
                "last_action_side": self._last_action_side,
            },
            "metrics": {
                "swap_count_total": self._swap_count_total,
                "buy_count": self._buy_count,
                "sell_count": self._sell_count,
                "completed_cycles": self._completed_cycles,
                "realized_pnl_bnb_total": _safe(self._realized_pnl_bnb_total),
                "last_realized_pnl_bnb": _safe(self._last_realized_pnl_bnb),
                "last_entry_price": _safe(self._last_entry_price),
                "last_exit_price": _safe(self._last_exit_price),
                "last_entry_ema_fast": _safe(self._last_entry_ema_fast),
                "last_entry_ema_slow": _safe(self._last_entry_ema_slow),
                "last_exit_ema_fast": _safe(self._last_exit_ema_fast),
                "last_exit_ema_slow": _safe(self._last_exit_ema_slow),
                "last_fee_estimate_quote": _safe(self._last_fee_estimate_quote),
                "last_slippage_estimate_quote": _safe(self._last_slippage_estimate_quote),
            },
        }

    def get_persistent_state(self) -> dict[str, Any]:
        return {
            "startup_armed": self._startup_armed,
            "last_relation": self._last_relation,
            "last_processed_candle_id": self._last_processed_candle_id,
            "cooldown_until_candle_id": self._cooldown_until_candle_id,
            "active_side": self._active_side,
            "last_action_side": self._last_action_side,
            "swap_count_total": self._swap_count_total,
            "buy_count": self._buy_count,
            "sell_count": self._sell_count,
            "completed_cycles": self._completed_cycles,
            "realized_pnl_bnb_total": str(self._realized_pnl_bnb_total),
            "last_realized_pnl_bnb": str(self._last_realized_pnl_bnb),
            "last_entry_price": _safe(self._last_entry_price),
            "last_exit_price": _safe(self._last_exit_price),
            "last_entry_ema_fast": _safe(self._last_entry_ema_fast),
            "last_entry_ema_slow": _safe(self._last_entry_ema_slow),
            "last_exit_ema_fast": _safe(self._last_exit_ema_fast),
            "last_exit_ema_slow": _safe(self._last_exit_ema_slow),
            "open_cycle": {
                k: _safe(v) for k, v in (self._open_cycle or {}).items()
            },
        }

    def load_persistent_state(self, state: dict[str, Any]) -> None:
        self._startup_armed = bool(state.get("startup_armed", False))
        self._last_relation = state.get("last_relation")
        self._last_processed_candle_id = state.get("last_processed_candle_id")
        self._cooldown_until_candle_id = state.get("cooldown_until_candle_id")
        self._active_side = state.get("active_side")
        self._last_action_side = state.get("last_action_side")

        self._swap_count_total = int(state.get("swap_count_total", 0) or 0)
        self._buy_count = int(state.get("buy_count", 0) or 0)
        self._sell_count = int(state.get("sell_count", 0) or 0)
        self._completed_cycles = int(state.get("completed_cycles", 0) or 0)

        self._realized_pnl_bnb_total = _to_decimal(state.get("realized_pnl_bnb_total"))
        self._last_realized_pnl_bnb = _to_decimal(state.get("last_realized_pnl_bnb"))
        self._last_entry_price = _to_decimal(state.get("last_entry_price")) if state.get("last_entry_price") is not None else None
        self._last_exit_price = _to_decimal(state.get("last_exit_price")) if state.get("last_exit_price") is not None else None
        self._last_entry_ema_fast = _to_decimal(state.get("last_entry_ema_fast")) if state.get("last_entry_ema_fast") is not None else None
        self._last_entry_ema_slow = _to_decimal(state.get("last_entry_ema_slow")) if state.get("last_entry_ema_slow") is not None else None
        self._last_exit_ema_fast = _to_decimal(state.get("last_exit_ema_fast")) if state.get("last_exit_ema_fast") is not None else None
        self._last_exit_ema_slow = _to_decimal(state.get("last_exit_ema_slow")) if state.get("last_exit_ema_slow") is not None else None

        open_cycle_raw = state.get("open_cycle") or {}
        self._open_cycle = {
            "entry_bnb_spent": _to_decimal(open_cycle_raw.get("entry_bnb_spent")),
            "entry_price": _to_decimal(open_cycle_raw.get("entry_price")),
            "entry_fast": _to_decimal(open_cycle_raw.get("entry_fast")) if open_cycle_raw.get("entry_fast") is not None else None,
            "entry_slow": _to_decimal(open_cycle_raw.get("entry_slow")) if open_cycle_raw.get("entry_slow") is not None else None,
        } if open_cycle_raw else None

    def get_open_positions(self):
        from almanak.framework.teardown import PositionInfo, PositionType, TeardownPositionSummary

        positions = []
        market = self.create_market_snapshot()
        base_balance = market.balance(self.base_token)
        if _to_decimal(getattr(base_balance, "balance", None)) > Decimal("0"):
            positions.append(
                PositionInfo(
                    position_type=PositionType.TOKEN,
                    position_id=f"{self.base_token.lower()}_spot",
                    chain=self.chain,
                    protocol=self.protocol,
                    value_usd=_to_decimal(getattr(base_balance, "balance_usd", None)),
                    details={"asset": self.base_token, "quote": self.quote_token},
                )
            )

        return TeardownPositionSummary(
            deployment_id=getattr(self, "deployment_id", self.STRATEGY_NAME),
            timestamp=datetime.now(UTC),
            positions=positions,
        )

    def generate_teardown_intents(self, mode=None, market=None) -> list[Intent]:
        from almanak.framework.teardown import TeardownMode

        snapshot = market or self.create_market_snapshot()
        base_balance = snapshot.balance(self.base_token)
        if _to_decimal(getattr(base_balance, "balance", None)) <= Decimal("0"):
            return []

        max_slippage = Decimal("0.03") if mode == TeardownMode.HARD else self._slippage_decimal
        return [
            Intent.swap(
                from_token=self.base_token,
                to_token=self.quote_token,
                amount="all",
                max_slippage=max_slippage,
                max_price_impact=self._price_impact_decimal,
                protocol=self.protocol,
            )
        ]

    @property
    def _slippage_decimal(self) -> Decimal:
        return Decimal(str(self.max_slippage_bps)) / Decimal("10000")

    @property
    def _price_impact_decimal(self) -> Decimal:
        return Decimal(str(self.max_price_impact_bps)) / Decimal("10000")

    def _relation(self, fast_ema: Decimal, slow_ema: Decimal) -> str:
        if fast_ema > slow_ema:
            return "above"
        if fast_ema < slow_ema:
            return "below"
        return "equal"

    def _candle_id(self, ts: datetime | None) -> int:
        timestamp = ts if isinstance(ts, datetime) else datetime.now(UTC)
        return int(timestamp.timestamp()) // 300

    def _safe_price(self, market: MarketSnapshot, token: str) -> Decimal | None:
        try:
            return _to_decimal(market.price(token))
        except ValueError:
            return None

    def _determine_active_side(self, market: MarketSnapshot, quote_balance: Any, base_balance: Any) -> str:
        quote_amount = _to_decimal(getattr(quote_balance, "balance", None))
        base_amount = _to_decimal(getattr(base_balance, "balance", None))

        if quote_amount > Decimal("0") and base_amount <= Decimal("0"):
            return self.quote_token
        if base_amount > Decimal("0") and quote_amount <= Decimal("0"):
            return self.base_token

        quote_usd = _to_decimal(getattr(quote_balance, "balance_usd", None))
        base_usd = _to_decimal(getattr(base_balance, "balance_usd", None))

        if quote_usd == Decimal("0") and quote_amount > Decimal("0"):
            quote_price = self._safe_price(market, self.quote_token)
            quote_usd = quote_amount * quote_price if quote_price is not None else Decimal("0")
        if base_usd == Decimal("0") and base_amount > Decimal("0"):
            base_price = self._safe_price(market, self.base_token)
            base_usd = base_amount * base_price if base_price is not None else Decimal("0")

        if base_usd > quote_usd:
            return self.base_token
        return self.quote_token

    def _extract_fee_estimate(self, result: Any) -> Decimal:
        extracted = getattr(result, "extracted_data", {}) or {}
        return _to_decimal(extracted.get("fee_quote") or extracted.get("fee_usd"))

    def _extract_slippage_estimate(self, result: Any) -> Decimal:
        extracted = getattr(result, "extracted_data", {}) or {}
        direct = extracted.get("slippage_quote") or extracted.get("slippage_usd")
        if direct is not None:
            return _to_decimal(direct)
        impact_bps = extracted.get("price_impact_bps")
        if impact_bps is not None:
            return _to_decimal(impact_bps) / Decimal("10000")
        return Decimal("0")

    def _extract_bnb_out(self, result: Any, pending: dict[str, Any]) -> Decimal:
        swap_amounts = getattr(result, "swap_amounts", None)
        if swap_amounts is not None:
            out_decimal = getattr(swap_amounts, "amount_out_decimal", None)
            if out_decimal is not None:
                return _to_decimal(out_decimal)

        extracted = getattr(result, "extracted_data", {}) or {}
        for key in ("amount_out_quote", "amount_out_bnb", "quote_received"):
            if key in extracted:
                return _to_decimal(extracted.get(key))

        return _to_decimal(pending.get("bnb_out_estimate"))
