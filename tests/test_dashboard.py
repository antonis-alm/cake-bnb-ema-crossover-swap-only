import sys
import types
from decimal import Decimal
from unittest.mock import MagicMock


def _streamlit_noop(*args, **kwargs):
    if len(args) == 1 and callable(args[0]) and not kwargs:
        return args[0]
    return None


if "streamlit" not in sys.modules:
    streamlit_stub = types.ModuleType("streamlit")
    streamlit_stub.__getattr__ = lambda _name: _streamlit_noop
    sys.modules["streamlit"] = streamlit_stub

from dashboard.ui import (
    _compute_dashboard_snapshot,
    _extract_strategy_status,
    _render_cycle_metrics,
    _render_ema_state,
    render_custom_dashboard,
)


def test_compute_dashboard_snapshot_cooldown_and_signal_text():
    snapshot = _compute_dashboard_snapshot(
        {
            "state": {
                "last_relation": "above",
                "active_side": "CAKE",
                "last_processed_candle_id": 100,
                "cooldown_until_candle_id": 102,
            },
            "metrics": {},
        }
    )

    assert snapshot["cooldown_remaining"] == 2
    assert "BULLISH" in snapshot["signal_text"]
    assert "active side: CAKE" in snapshot["signal_text"]


def test_extract_strategy_status_falls_back_to_api_client():
    api_client = MagicMock()
    api_client.get_status.return_value = {"state": {"active_side": "BNB"}, "metrics": {"swap_count_total": 4}}

    status = _extract_strategy_status({}, api_client)

    assert status["state"]["active_side"] == "BNB"
    assert status["metrics"]["swap_count_total"] == 4


def test_render_custom_dashboard_uses_ta_template(monkeypatch):
    strategy_config = {
        "base_token": "CAKE",
        "quote_token": "BNB",
        "chain": "bsc",
        "protocol": "pancakeswap_v3",
        "timeframe": "5m",
        "fast_ema_period": 5,
        "slow_ema_period": 10,
    }

    prepared_state = {
        "strategy_status": {
            "state": {
                "last_relation": "below",
                "active_side": "BNB",
                "last_processed_candle_id": 7,
                "cooldown_until_candle_id": 7,
            },
            "metrics": {
                "swap_count_total": 3,
                "completed_cycles": 1,
                "realized_pnl_bnb_total": "0.2",
            },
        }
    }

    prepare_mock = MagicMock(return_value=prepared_state)
    render_mock = MagicMock()
    state_panel_mock = MagicMock()
    cycle_panel_mock = MagicMock()

    monkeypatch.setattr("dashboard.ui.prepare_ta_session_state", prepare_mock)
    monkeypatch.setattr("dashboard.ui.render_ta_dashboard", render_mock)
    monkeypatch.setattr("dashboard.ui._render_ema_state", state_panel_mock)
    monkeypatch.setattr("dashboard.ui._render_cycle_metrics", cycle_panel_mock)

    render_custom_dashboard("dep-1", strategy_config, MagicMock(), {})

    assert prepare_mock.called
    config = prepare_mock.call_args.kwargs["config"]
    assert config.indicator_name == "CAKE/BNB EMA Crossover"
    assert config.indicator_period == 5
    assert config.secondary_periods == [10]

    assert prepared_state["ema_signal_text"].startswith("BEARISH EMA relation")
    assert render_mock.called


def test_render_helpers_emit_metrics(monkeypatch):
    metric_calls = []

    class DummyColumn:
        def metric(self, label, value):
            metric_calls.append((label, value))

    monkeypatch.setattr("dashboard.ui.st.subheader", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("dashboard.ui.st.caption", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("dashboard.ui.st.columns", lambda n: [DummyColumn() for _ in range(n)])

    snapshot = {
        "state": {
            "active_side": "CAKE",
            "last_relation": "above",
            "last_action_side": "buy",
        },
        "metrics": {
            "last_entry_ema_fast": "2.1",
            "last_entry_ema_slow": "2.0",
            "last_exit_ema_fast": "2.5",
            "last_exit_ema_slow": "2.4",
            "completed_cycles": 2,
            "swap_count_total": 4,
            "buy_count": 2,
            "sell_count": 2,
            "realized_pnl_bnb_total": Decimal("0.3"),
            "last_realized_pnl_bnb": Decimal("0.1"),
            "last_fee_estimate_quote": "0.01",
            "last_slippage_estimate_quote": "0.02",
        },
        "cooldown_remaining": 0,
    }

    _render_ema_state(snapshot, {"fast_ema_period": 5, "slow_ema_period": 10, "timeframe": "5m"})
    _render_cycle_metrics(snapshot, "BNB")

    labels = {label for label, _ in metric_calls}
    assert "Active Side" in labels
    assert "Cooldown" in labels
    assert "Completed Cycles" in labels
    assert "Realized PnL (BNB)" in labels
