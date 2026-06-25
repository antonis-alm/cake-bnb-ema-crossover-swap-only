from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable

try:
    import streamlit as st
except ModuleNotFoundError:  # pragma: no cover
    class _StreamlitStub:
        def __getattr__(self, _name: str):
            def _noop(*_args, **_kwargs):
                return None

            return _noop

    st = _StreamlitStub()

try:
    from almanak.framework.dashboard.templates import (
        TADashboardConfig,
        prepare_ta_session_state,
        render_ta_dashboard,
    )
except Exception:  # pragma: no cover
    @dataclass
    class TADashboardConfig:
        indicator_name: str
        indicator_period: int = 14
        secondary_periods: list[int] = field(default_factory=list)
        signal_type: str = "reversion"
        chain: str = "bsc"
        protocol: str = "pancakeswap_v3"
        base_token: str = "CAKE"
        quote_token: str = "BNB"
        timeframe: str = "5m"
        custom_signal_fn: Callable[[dict[str, Any]], str] | None = None

    def prepare_ta_session_state(
        api_client: Any,
        session_state: dict[str, Any] | None = None,
        config: TADashboardConfig | None = None,
        *,
        deployment_id: str | None = None,
    ) -> dict[str, Any]:
        return dict(session_state or {})

    def render_ta_dashboard(
        deployment_id: str,
        strategy_config: dict[str, Any],
        session_state: dict[str, Any],
        config: TADashboardConfig,
    ) -> None:
        return None


def _to_decimal(value: Any, default: Decimal = Decimal("0")) -> Decimal:
    if value is None:
        return default
    try:
        return Decimal(str(value))
    except Exception:
        return default


def _extract_strategy_status(session_state: dict[str, Any], api_client: Any) -> dict[str, Any]:
    candidates = [
        session_state.get("strategy_status"),
        session_state.get("status"),
        session_state.get("runtime_status"),
    ]
    for candidate in candidates:
        if isinstance(candidate, dict) and ("state" in candidate or "metrics" in candidate):
            return candidate

    if isinstance(session_state.get("state"), dict) or isinstance(session_state.get("metrics"), dict):
        return {
            "state": session_state.get("state", {}),
            "metrics": session_state.get("metrics", {}),
        }

    if api_client is not None and hasattr(api_client, "get_status"):
        try:
            status = api_client.get_status()
            if isinstance(status, dict):
                return status
        except Exception:
            return {"state": {}, "metrics": {}}

    return {"state": {}, "metrics": {}}


def _compute_dashboard_snapshot(status: dict[str, Any]) -> dict[str, Any]:
    state = status.get("state", {}) if isinstance(status.get("state"), dict) else {}
    metrics = status.get("metrics", {}) if isinstance(status.get("metrics"), dict) else {}

    last_processed = state.get("last_processed_candle_id")
    cooldown_until = state.get("cooldown_until_candle_id")
    cooldown_remaining: int | None = None
    if isinstance(last_processed, int) and isinstance(cooldown_until, int):
        cooldown_remaining = max(0, cooldown_until - last_processed)

    relation = str(state.get("last_relation", "unknown")).lower()
    if relation == "above":
        direction = "bullish"
    elif relation == "below":
        direction = "bearish"
    else:
        direction = "neutral"

    active_side = str(state.get("active_side") or "none")
    cooldown_text = "ready" if (cooldown_remaining is None or cooldown_remaining == 0) else f"{cooldown_remaining} candles"
    signal_text = f"{direction.upper()} EMA relation ({relation}); active side: {active_side}; cooldown: {cooldown_text}."

    return {
        "state": state,
        "metrics": metrics,
        "cooldown_remaining": cooldown_remaining,
        "signal_text": signal_text,
    }


def _ema_signal_text(state: dict[str, Any]) -> str:
    return str(state.get("ema_signal_text", "EMA signal unavailable."))


def _render_ema_state(snapshot: dict[str, Any], strategy_config: dict[str, Any]) -> None:
    state = snapshot.get("state", {})
    metrics = snapshot.get("metrics", {})
    cooldown_remaining = snapshot.get("cooldown_remaining")

    st.subheader("EMA Crossover State")

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Active Side", str(state.get("active_side") or "N/A"))
    c2.metric("EMA Relation", str(state.get("last_relation") or "N/A").upper())
    c3.metric("Cooldown", "Ready" if (cooldown_remaining is None or cooldown_remaining == 0) else f"{cooldown_remaining} candle(s)")
    c4.metric("Last Action", str(state.get("last_action_side") or "N/A").upper())

    fast_period = int(strategy_config.get("fast_ema_period", 5))
    slow_period = int(strategy_config.get("slow_ema_period", 10))
    st.caption(f"Fast EMA: {fast_period} | Slow EMA: {slow_period} | Timeframe: {strategy_config.get('timeframe', '5m')}")

    e1, e2, e3, e4 = st.columns(4)
    e1.metric(f"Last Entry EMA({fast_period})", str(metrics.get("last_entry_ema_fast", "N/A")))
    e2.metric(f"Last Entry EMA({slow_period})", str(metrics.get("last_entry_ema_slow", "N/A")))
    e3.metric(f"Last Exit EMA({fast_period})", str(metrics.get("last_exit_ema_fast", "N/A")))
    e4.metric(f"Last Exit EMA({slow_period})", str(metrics.get("last_exit_ema_slow", "N/A")))


def _render_cycle_metrics(snapshot: dict[str, Any], quote_token: str) -> None:
    metrics = snapshot.get("metrics", {})

    realized_total = _to_decimal(metrics.get("realized_pnl_bnb_total"))
    realized_last = _to_decimal(metrics.get("last_realized_pnl_bnb"))

    st.subheader("Cycle & PnL Metrics")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Completed Cycles", str(metrics.get("completed_cycles", 0)))
    c2.metric("Total Swaps", str(metrics.get("swap_count_total", 0)))
    c3.metric("Buys / Sells", f"{metrics.get('buy_count', 0)} / {metrics.get('sell_count', 0)}")
    c4.metric(f"Realized PnL ({quote_token})", f"{realized_total:+f}")

    p1, p2, p3 = st.columns(3)
    p1.metric(f"Last Cycle PnL ({quote_token})", f"{realized_last:+f}")
    p2.metric(f"Last Fee ({quote_token})", f"{_to_decimal(metrics.get('last_fee_estimate_quote')):f}")
    p3.metric(f"Last Slippage ({quote_token})", f"{_to_decimal(metrics.get('last_slippage_estimate_quote')):f}")


def render_custom_dashboard(
    deployment_id: str,
    strategy_config: dict[str, Any],
    api_client: Any,
    session_state: dict[str, Any],
) -> None:
    indicator_name = f"{strategy_config.get('base_token', 'BASE')}/{strategy_config.get('quote_token', 'QUOTE')} EMA Crossover"
    config = TADashboardConfig(
        indicator_name=indicator_name,
        indicator_period=int(strategy_config.get("fast_ema_period", 5)),
        secondary_periods=[int(strategy_config.get("slow_ema_period", 10))],
        signal_type="momentum",
        chain=str(strategy_config.get("chain", "bsc")),
        protocol=str(strategy_config.get("protocol", "pancakeswap_v3")),
        base_token=str(strategy_config.get("base_token", "CAKE")),
        quote_token=str(strategy_config.get("quote_token", "BNB")),
        timeframe=str(strategy_config.get("timeframe", "5m")),
        custom_signal_fn=_ema_signal_text,
    )

    session_state = prepare_ta_session_state(
        api_client,
        session_state=session_state,
        config=config,
        deployment_id=deployment_id,
    )

    status = _extract_strategy_status(session_state, api_client)
    snapshot = _compute_dashboard_snapshot(status)

    session_state["ema_signal_text"] = snapshot["signal_text"]

    _render_ema_state(snapshot, strategy_config)
    _render_cycle_metrics(snapshot, str(strategy_config.get("quote_token", "BNB")))

    render_ta_dashboard(deployment_id, strategy_config, session_state, config)
