"""The entry-time regime **level** gate.

The intelligence layer pauses new entries on a regime *change*. Nothing fires
when a strategy is deployed into a market that was already hostile — VIX 45,
or a trending tape — because nothing changed. These tests hold the gate to the
complementary promise: judge the level *at entry*, and say so out loud.

Axes are the ones that exist: the VIX level, the trend factor and the IV/RV
edge. ADX does not exist in this codebase, so there is no ADX axis to test —
the trend factor stands in for it and the parameter is named for the factor.
"""

from __future__ import annotations

import pytest

from backtest.intelligence.factors import Factor
from backtest.plugins import discover_plugins
from backtest.strategy import regime_gate
from backtest.strategy.intent import Direction, MarketView
from backtest.strategy.registry import get_strategy
from backtest.strategy.regime_gate import (
    REASON_IV_RV,
    REASON_NO_DATA,
    REASON_TREND,
    REASON_VIX_HIGH,
    REASON_VIX_LOW,
    RegimeGate,
    RegimeLevels,
    evaluate_entry,
    gate_from_strategy,
    levels_from_snapshot,
)


@pytest.fixture(scope="module", autouse=True)
def _plugins_loaded():
    discover_plugins(force=True)


@pytest.fixture(autouse=True)
def _clean_provider():
    """No ambient feed between tests — every level here is declared."""
    regime_gate.register_levels_provider(None)
    yield
    regime_gate.register_levels_provider(None)


def _view() -> MarketView:
    return MarketView(
        direction=Direction.NEUTRAL,
        confidence=1.0,
        underlying="NIFTY",
        spot_price=25000.0,
        bar_timestamp=None,
    )


def _in_band() -> RegimeLevels:
    return RegimeLevels(
        vix=20.0, trend="range", iv_rv_status="sell_vol", iv_rv_edge=2.0,
        source="test",
    )


# ---------------------------------------------------------------------------
# Axes
# ---------------------------------------------------------------------------


def test_inside_the_band_is_allowed():
    decision = RegimeGate(vix_min=15.0, vix_max=30.0).evaluate(_in_band())

    assert decision.allowed is True
    assert decision.reasons == ()
    assert decision.observed["vix"] == 20.0


@pytest.mark.parametrize(
    "vix, reason", [(12.0, REASON_VIX_LOW), (45.0, REASON_VIX_HIGH)]
)
def test_vix_outside_the_band_is_refused(vix, reason):
    levels = RegimeLevels(vix=vix, trend="range", source="test")

    decision = RegimeGate(vix_min=15.0, vix_max=30.0).evaluate(levels)

    assert decision.blocked is True
    assert reason in decision.reasons


def test_trending_factor_refuses_a_premium_entry():
    levels = RegimeLevels(vix=20.0, trend="up", source="test")

    decision = RegimeGate(vix_min=15.0, vix_max=30.0, block_trending=True).evaluate(
        levels
    )

    assert decision.blocked is True
    assert REASON_TREND in decision.reasons


def test_trend_axis_can_be_switched_off():
    levels = RegimeLevels(vix=20.0, trend="down", source="test")

    decision = RegimeGate(vix_min=15.0, vix_max=30.0, block_trending=False).evaluate(
        levels
    )

    assert decision.allowed is True


def test_a_cheap_iv_rv_edge_is_refused():
    levels = RegimeLevels(vix=20.0, trend="range", iv_rv_edge=-3.0, source="test")

    decision = RegimeGate(vix_min=15.0, vix_max=30.0, iv_rv_min_edge=0.0).evaluate(
        levels
    )

    assert decision.blocked is True
    assert REASON_IV_RV in decision.reasons


def test_a_rich_iv_rv_edge_is_allowed():
    levels = RegimeLevels(vix=20.0, trend="range", iv_rv_edge=4.5, source="test")

    decision = RegimeGate(vix_min=15.0, vix_max=30.0, iv_rv_min_edge=0.0).evaluate(
        levels
    )

    assert decision.allowed is True


# ---------------------------------------------------------------------------
# Modes: off / shadow / enforce
# ---------------------------------------------------------------------------


def test_off_mode_allows_and_still_records_its_mode():
    decision = RegimeGate(mode="off", vix_max=10.0).evaluate(
        RegimeLevels(vix=45.0, source="test")
    )

    assert decision.allowed is True
    assert decision.refused is False
    assert decision.mode == "off"
    assert decision.observed["vix"] == 45.0


def test_shadow_mode_records_the_refusal_without_blocking():
    decision = RegimeGate(mode="shadow", vix_max=30.0).evaluate(
        RegimeLevels(vix=45.0, trend="range", source="test")
    )

    assert decision.allowed is True, "shadow must never block"
    assert decision.refused is True, "shadow must still record what it would do"
    assert REASON_VIX_HIGH in decision.reasons
    assert any("shadow" in note for note in decision.notes)
    assert decision.as_dict()["blocked"] is False


def test_an_unknown_mode_is_refused_rather_than_guessed():
    with pytest.raises(ValueError, match="mode must be one of"):
        RegimeGate(mode="strictish")


def test_an_inverted_vix_band_is_refused():
    with pytest.raises(ValueError, match="is above vix_max"):
        RegimeGate(vix_min=30.0, vix_max=15.0)


# ---------------------------------------------------------------------------
# Missing data is never a silent pass
# ---------------------------------------------------------------------------


def test_missing_data_is_a_note_by_default():
    decision = RegimeGate(vix_min=15.0, vix_max=30.0).evaluate(None)

    assert decision.allowed is True
    assert "no regime data" in decision.notes
    assert decision.observed["source"] == "none"


def test_missing_data_is_a_refusal_when_the_strategy_requires_it():
    decision = RegimeGate(
        vix_min=15.0, vix_max=30.0, require_data=True
    ).evaluate(None)

    assert decision.blocked is True
    assert REASON_NO_DATA in decision.reasons


def test_one_missing_axis_is_named_even_when_others_are_present():
    decision = RegimeGate(
        vix_min=15.0, vix_max=30.0, block_trending=True
    ).evaluate(RegimeLevels(vix=20.0, trend=None, source="test"))

    assert decision.allowed is True
    assert "trend unavailable" in decision.notes


# ---------------------------------------------------------------------------
# Snapshot -> levels
# ---------------------------------------------------------------------------


def test_levels_are_read_from_the_intelligence_snapshot():
    snapshot = {
        "regime": "range_low_vol",
        "vix": 19.4,
        "factors": [
            Factor(key="trend", label="Trend", status="range", tone="neutral"),
            Factor(
                key="iv_rv",
                label="IV/RV",
                status="sell_vol",
                tone="positive",
                value=3.5,
            ),
        ],
    }

    levels = levels_from_snapshot(snapshot)

    assert levels.vix == 19.4
    assert levels.trend == "range"
    assert levels.iv_rv_status == "sell_vol"
    assert levels.iv_rv_edge == 3.5
    assert levels.source.startswith("intelligence")


def test_a_stale_vix_is_dropped_when_the_regime_is_unknown():
    """A number attached to an unknown regime is not a reading — it is a leftover."""
    levels = levels_from_snapshot(
        {"regime": "unknown", "vix": 31.2, "factors": []}
    )

    assert levels.vix is None


def test_dict_shaped_factors_work_too():
    levels = levels_from_snapshot(
        {
            "regime": "range",
            "vix": 18.0,
            "factors": [{"key": "trend", "status": "down", "value": None}],
        }
    )

    assert levels.trend == "down"


def test_an_empty_snapshot_is_no_data():
    levels = levels_from_snapshot(None)

    assert levels.source == "none"
    assert levels.vix is None


# ---------------------------------------------------------------------------
# Strategy -> gate
# ---------------------------------------------------------------------------


def test_gate_falls_back_to_the_strategy_declared_vix_band():
    class _Declared:
        name = "declared"
        regime_vix_range = (15.0, 30.0)

    gate = gate_from_strategy(_Declared())

    assert gate.mode == "enforce"
    assert (gate.vix_min, gate.vix_max) == (15.0, 30.0)


def test_gate_params_on_the_plugin_win_over_the_declared_band():
    strategy = get_strategy("iron_condor")()
    strategy.regime_vix_min = 18.0
    strategy.regime_vix_max = 26.0
    strategy.regime_gate_mode = "shadow"

    gate = gate_from_strategy(strategy)

    assert gate.mode == "shadow"
    assert (gate.vix_min, gate.vix_max) == (18.0, 26.0)


# ---------------------------------------------------------------------------
# Plugin integration — the gate sits on the entry, not on an alert
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("strategy_name", ["iron_fly", "iron_condor", "broken_wing_butterfly"])
def test_entry_is_blocked_by_a_hostile_level(strategy_name):
    regime_gate.register_levels_provider(
        lambda: RegimeLevels(vix=45.0, trend="range", iv_rv_edge=1.0, source="test")
    )
    strategy = get_strategy(strategy_name)()

    intent = strategy.build_opening_intent(_view())

    assert intent is None
    decision = strategy.last_regime_decision
    assert decision["blocked"] is True
    assert REASON_VIX_HIGH in decision["reasons"]


@pytest.mark.parametrize("strategy_name", ["iron_fly", "iron_condor", "broken_wing_butterfly"])
def test_entry_passes_and_carries_its_legs_when_the_level_is_fine(strategy_name):
    regime_gate.register_levels_provider(lambda: _in_band())
    strategy = get_strategy(strategy_name)()

    intent = strategy.build_opening_intent(_view())

    assert intent is not None
    assert intent["legs"], "the leg plan must still ride along"
    assert strategy.last_regime_decision["allowed"] is True


def test_shadow_mode_lets_the_entry_through_and_keeps_the_evidence():
    regime_gate.register_levels_provider(
        lambda: RegimeLevels(vix=48.0, trend="up", source="test")
    )
    strategy = get_strategy("iron_condor")()
    strategy.regime_gate_mode = "shadow"

    intent = strategy.build_opening_intent(_view())

    assert intent is not None
    decision = strategy.last_regime_decision
    assert decision["allowed"] is True
    assert decision["refused"] is True
    assert REASON_VIX_HIGH in decision["reasons"]
    assert REASON_TREND in decision["reasons"]


def test_a_cold_feed_does_not_silently_stop_a_strategy():
    """A feed that answers "no data": entries pass, with the gap recorded.

    The cold feed is registered explicitly rather than assumed. Leaving the
    provider unset made this test depend on whether some earlier test in the
    process had built the portfolio-manager singleton — the gate would then
    find a live snapshot and legitimately refuse, so the test failed by test
    order rather than by behaviour.
    """
    regime_gate.register_levels_provider(lambda: None)
    strategy = get_strategy("iron_condor")()

    intent = strategy.build_opening_intent(_view())

    assert intent is not None
    assert "no regime data" in strategy.last_regime_decision["notes"]


def test_evaluate_entry_survives_a_strategy_that_refuses_attributes():
    """Record-keeping is defensive: a frozen/slotted strategy must not raise."""

    class _Frozen:
        __slots__ = ()
        name = "frozen"

        @property
        def regime_gate_mode(self):
            return "enforce"

        def __setattr__(self, key, value):  # noqa: D105
            raise AttributeError("frozen")

    decision = evaluate_entry(_Frozen(), RegimeLevels(vix=20.0, source="test"))

    assert decision.allowed is True
