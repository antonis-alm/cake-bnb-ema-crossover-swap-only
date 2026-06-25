from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from strategy import CakeBnbEmaCrossoverSwapOnlyStrategy


@pytest.fixture
def config() -> dict:
    return {
        "chain": "bsc",
        "protocol": "pancakeswap_v3",
        "base_token": "CAKE",
        "quote_token": "BNB",
        "timeframe": "5m",
        "fast_ema_period": 5,
        "slow_ema_period": 10,
        "buy_quote_balance_pct": "0.95",
        "sell_base_balance_pct": "1.0",
        "cooldown_confirmed_candles": 1,
        "max_slippage_bps": 50,
        "max_price_impact_bps": 50,
        "force_action": "",
    }


@pytest.fixture
def strategy(config: dict) -> CakeBnbEmaCrossoverSwapOnlyStrategy:
    return CakeBnbEmaCrossoverSwapOnlyStrategy(
        config=config,
        chain="bsc",
        wallet_address="0x" + "1" * 40,
    )


def _market(
    *,
    ts: datetime,
    ema_fast: Decimal = Decimal("10"),
    ema_slow: Decimal = Decimal("9"),
    bnb_balance: Decimal = Decimal("10"),
    bnb_usd: Decimal = Decimal("6000"),
    cake_balance: Decimal = Decimal("0"),
    cake_usd: Decimal = Decimal("0"),
    bnb_price: Decimal = Decimal("600"),
    cake_price: Decimal = Decimal("3"),
    ema_error: str | None = None,
    balance_error: str | None = None,
) -> MagicMock:
    market = MagicMock()
    market.timestamp = ts
    market.chain = "bsc"

    def balance_side_effect(token: str):
        if balance_error:
            raise ValueError(balance_error)
        if token == "BNB":
            return SimpleNamespace(balance=bnb_balance, balance_usd=bnb_usd)
        if token == "CAKE":
            return SimpleNamespace(balance=cake_balance, balance_usd=cake_usd)
        raise ValueError("unsupported token")

    def ema_side_effect(token: str, period: int, timeframe: str | None = None):
        if ema_error:
            raise ValueError(ema_error)
        if token != "CAKE":
            raise ValueError("unsupported token")
        if period == 5:
            return SimpleNamespace(value=ema_fast)
        if period == 10:
            return SimpleNamespace(value=ema_slow)
        raise ValueError("unsupported period")

    def price_side_effect(token: str):
        if token == "BNB":
            return bnb_price
        if token == "CAKE":
            return cake_price
        raise ValueError("unsupported token")

    market.balance.side_effect = balance_side_effect
    market.ema.side_effect = ema_side_effect
    market.price.side_effect = price_side_effect
    return market


def _intent_type(intent) -> str:
    return getattr(getattr(intent, "intent_type", None), "value", "")


class TestDecideLogic:
    def test_startup_requires_new_crossover(self, strategy: CakeBnbEmaCrossoverSwapOnlyStrategy):
        t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        first = strategy.decide(_market(ts=t0, ema_fast=Decimal("11"), ema_slow=Decimal("10")))
        second = strategy.decide(_market(ts=t0 + timedelta(minutes=5), ema_fast=Decimal("12"), ema_slow=Decimal("10")))

        assert _intent_type(first) == "HOLD"
        assert "waiting for a new crossover" in (first.reason or "")
        assert _intent_type(second) == "HOLD"

    def test_cross_up_buys_95_percent_bnb(self, strategy: CakeBnbEmaCrossoverSwapOnlyStrategy):
        t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        strategy.decide(_market(ts=t0, ema_fast=Decimal("8"), ema_slow=Decimal("10")))

        intent = strategy.decide(
            _market(ts=t0 + timedelta(minutes=5), ema_fast=Decimal("11"), ema_slow=Decimal("10"), bnb_balance=Decimal("10"))
        )

        assert _intent_type(intent) == "SWAP"
        assert intent.from_token == "BNB"
        assert intent.to_token == "CAKE"
        assert intent.amount == Decimal("9.50")
        assert intent.max_slippage == Decimal("0.005")
        assert intent.max_price_impact == Decimal("0.005")

    def test_cross_down_sells_all_cake(self, strategy: CakeBnbEmaCrossoverSwapOnlyStrategy):
        t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        strategy._active_side = "CAKE"
        strategy._startup_armed = True
        strategy._last_relation = "above"

        intent = strategy.decide(
            _market(
                ts=t0,
                ema_fast=Decimal("8"),
                ema_slow=Decimal("10"),
                bnb_balance=Decimal("0"),
                cake_balance=Decimal("120"),
                cake_usd=Decimal("360"),
            )
        )

        assert _intent_type(intent) == "SWAP"
        assert intent.from_token == "CAKE"
        assert intent.to_token == "BNB"
        assert intent.amount == "all"

    def test_duplicate_guard_holds_when_already_on_target_side(self, strategy: CakeBnbEmaCrossoverSwapOnlyStrategy):
        t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        strategy._active_side = "CAKE"
        strategy._startup_armed = True
        strategy._last_relation = "below"

        intent = strategy.decide(_market(ts=t0, ema_fast=Decimal("11"), ema_slow=Decimal("10")))

        assert _intent_type(intent) == "HOLD"
        assert "already on target side" in (intent.reason or "")

    def test_equal_ema_holds(self, strategy: CakeBnbEmaCrossoverSwapOnlyStrategy):
        t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        strategy._startup_armed = True
        strategy._last_relation = "above"

        intent = strategy.decide(_market(ts=t0, ema_fast=Decimal("10"), ema_slow=Decimal("10")))

        assert _intent_type(intent) == "HOLD"
        assert "EMA values equal" in (intent.reason or "")

    def test_cooldown_blocks_trade_for_one_candle(self, strategy: CakeBnbEmaCrossoverSwapOnlyStrategy):
        t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        strategy.decide(_market(ts=t0, ema_fast=Decimal("8"), ema_slow=Decimal("10")))
        buy_intent = strategy.decide(_market(ts=t0 + timedelta(minutes=5), ema_fast=Decimal("11"), ema_slow=Decimal("10")))
        assert _intent_type(buy_intent) == "SWAP"

        buy_result = SimpleNamespace(swap_amounts=SimpleNamespace(amount_in_decimal=Decimal("9.5"), amount_out_decimal=Decimal("190")), extracted_data={})
        strategy.on_intent_executed(buy_intent, success=True, result=buy_result)

        hold = strategy.decide(
            _market(
                ts=t0 + timedelta(minutes=10),
                ema_fast=Decimal("8"),
                ema_slow=Decimal("10"),
                bnb_balance=Decimal("0.5"),
                cake_balance=Decimal("190"),
                cake_usd=Decimal("570"),
            )
        )
        assert _intent_type(hold) == "HOLD"
        assert "Cooldown active" in (hold.reason or "")

    def test_market_data_unavailable_returns_hold(self, strategy: CakeBnbEmaCrossoverSwapOnlyStrategy):
        t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        intent = strategy.decide(_market(ts=t0, ema_error="missing ema"))
        assert _intent_type(intent) == "HOLD"
        assert "Market data unavailable" in (intent.reason or "")

    def test_force_action_buy_and_sell(self, config: dict):
        buy_cfg = dict(config)
        buy_cfg["force_action"] = "buy"
        buy_strategy = CakeBnbEmaCrossoverSwapOnlyStrategy(config=buy_cfg, chain="bsc", wallet_address="0x" + "1" * 40)
        buy_intent = buy_strategy.decide(_market(ts=datetime(2026, 1, 1, tzinfo=UTC), bnb_balance=Decimal("2")))
        assert _intent_type(buy_intent) == "SWAP"
        assert buy_intent.from_token == "BNB"

        sell_cfg = dict(config)
        sell_cfg["force_action"] = "sell"
        sell_strategy = CakeBnbEmaCrossoverSwapOnlyStrategy(config=sell_cfg, chain="bsc", wallet_address="0x" + "1" * 40)
        sell_intent = sell_strategy.decide(
            _market(ts=datetime(2026, 1, 1, tzinfo=UTC), bnb_balance=Decimal("0"), cake_balance=Decimal("30"), cake_usd=Decimal("90"))
        )
        assert _intent_type(sell_intent) == "SWAP"
        assert sell_intent.from_token == "CAKE"
        assert sell_intent.amount == "all"

    def test_start_with_both_assets_uses_larger_value_side(self, strategy: CakeBnbEmaCrossoverSwapOnlyStrategy):
        t0 = datetime(2026, 1, 1, tzinfo=UTC)
        strategy.decide(
            _market(
                ts=t0,
                ema_fast=Decimal("8"),
                ema_slow=Decimal("10"),
                bnb_balance=Decimal("1"),
                bnb_usd=Decimal("600"),
                cake_balance=Decimal("400"),
                cake_usd=Decimal("1200"),
            )
        )

        assert strategy._active_side == "CAKE"


class TestStateAndMetrics:
    def test_completed_cycle_realized_pnl_tracking(self, strategy: CakeBnbEmaCrossoverSwapOnlyStrategy):
        t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        strategy.decide(_market(ts=t0, ema_fast=Decimal("8"), ema_slow=Decimal("10")))
        buy_intent = strategy.decide(
            _market(ts=t0 + timedelta(minutes=5), ema_fast=Decimal("11"), ema_slow=Decimal("10"), bnb_balance=Decimal("10"))
        )

        buy_result = SimpleNamespace(
            swap_amounts=SimpleNamespace(amount_in_decimal=Decimal("9.5"), amount_out_decimal=Decimal("190")),
            extracted_data={"fee_quote": "0.01", "slippage_quote": "0.02"},
        )
        strategy.on_intent_executed(buy_intent, success=True, result=buy_result)

        sell_intent = strategy.decide(
            _market(
                ts=t0 + timedelta(minutes=15),
                ema_fast=Decimal("8"),
                ema_slow=Decimal("10"),
                bnb_balance=Decimal("0.5"),
                cake_balance=Decimal("190"),
                cake_usd=Decimal("570"),
                cake_price=Decimal("3.2"),
            )
        )
        assert _intent_type(sell_intent) == "SWAP"

        sell_result = SimpleNamespace(
            swap_amounts=SimpleNamespace(amount_in_decimal=Decimal("190"), amount_out_decimal=Decimal("10.1")),
            extracted_data={"fee_quote": "0.01", "slippage_quote": "0.03"},
        )
        strategy.on_intent_executed(sell_intent, success=True, result=sell_result)

        assert strategy._completed_cycles == 1
        assert strategy._last_realized_pnl_bnb == Decimal("0.6")
        assert strategy._realized_pnl_bnb_total == Decimal("0.6")
        assert strategy._last_entry_price is not None
        assert strategy._last_exit_price is not None

    def test_failed_execution_does_not_change_counts(self, strategy: CakeBnbEmaCrossoverSwapOnlyStrategy):
        intent = SimpleNamespace(intent_type=SimpleNamespace(value="SWAP"), from_token="BNB", to_token="CAKE")
        strategy.on_intent_executed(intent, success=False, result=SimpleNamespace(extracted_data={}))
        assert strategy._swap_count_total == 0

    def test_persistent_state_round_trip(self, strategy: CakeBnbEmaCrossoverSwapOnlyStrategy, config: dict):
        strategy._startup_armed = True
        strategy._last_relation = "above"
        strategy._active_side = "CAKE"
        strategy._swap_count_total = 4
        strategy._realized_pnl_bnb_total = Decimal("1.23")

        state = strategy.get_persistent_state()

        fresh = CakeBnbEmaCrossoverSwapOnlyStrategy(config=config, chain="bsc", wallet_address="0x" + "2" * 40)
        fresh.load_persistent_state(state)

        assert fresh._startup_armed is True
        assert fresh._last_relation == "above"
        assert fresh._active_side == "CAKE"
        assert fresh._swap_count_total == 4
        assert fresh._realized_pnl_bnb_total == Decimal("1.23")


class TestTeardown:
    def test_get_open_positions_reports_cake_holding(self, strategy: CakeBnbEmaCrossoverSwapOnlyStrategy):
        snapshot = _market(
            ts=datetime(2026, 1, 1, tzinfo=UTC),
            bnb_balance=Decimal("0.2"),
            cake_balance=Decimal("50"),
            cake_usd=Decimal("150"),
        )
        strategy.create_market_snapshot = lambda: snapshot

        summary = strategy.get_open_positions()
        assert len(summary.positions) == 1
        assert summary.positions[0].details["asset"] == "CAKE"

    def test_generate_teardown_intents_swap_to_quote(self, strategy: CakeBnbEmaCrossoverSwapOnlyStrategy):
        snapshot = _market(
            ts=datetime(2026, 1, 1, tzinfo=UTC),
            bnb_balance=Decimal("0"),
            cake_balance=Decimal("40"),
            cake_usd=Decimal("120"),
        )
        intents = strategy.generate_teardown_intents(market=snapshot)
        assert len(intents) == 1
        assert intents[0].from_token == "CAKE"
        assert intents[0].to_token == "BNB"
        assert intents[0].amount == "all"

    def test_generate_teardown_intents_empty_when_flat(self, strategy: CakeBnbEmaCrossoverSwapOnlyStrategy):
        snapshot = _market(
            ts=datetime(2026, 1, 1, tzinfo=UTC),
            bnb_balance=Decimal("1"),
            cake_balance=Decimal("0"),
            cake_usd=Decimal("0"),
        )
        intents = strategy.generate_teardown_intents(market=snapshot)
        assert intents == []
