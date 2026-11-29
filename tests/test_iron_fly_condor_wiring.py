"""Wiring tests: iron_fly / iron_condor plugins -> intent -> structure builder.

Proves the seam end to end without a broker:
    Strategy.params -> build_opening_intent()["legs"] -> MultiLegStructure.build()

Also pins the risk declaration (defined-risk, capped, inside the Layer-1
ceiling) and the plugin conformance battery, so a broken geometry or a silent
reversion to a naked straddle fails here rather than in paper.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from backtest.instruments.option import OptionContract
from backtest.options.structures import MultiLegStructure
from backtest.plugins import conformance_errors, discover_plugins
from backtest.strategy.intent import Direction, MarketView
from backtest.strategy.registry import get_strategy

EXPIRY = date(2026, 12, 3)
ATM = Decimal("25000")


def _contract(strike: int, option_type: str) -> OptionContract:
    return OptionContract(
        instrument_token=f"TOK-{strike}-{option_type}",
        trading_symbol=f"NIFTY{EXPIRY.strftime('%y%m')}{strike}{option_type}",
        underlying="NIFTY",
        expiry=EXPIRY,
        strike=Decimal(strike),
        option_type=option_type,
        lot_size=75,
        metadata={},
    )


def _chain() -> dict[Decimal, dict[str, OptionContract]]:
    strikes = [25000 + i * 50 for i in range(-20, 21)]
    return {
        Decimal(s): {"CE": _contract(s, "CE"), "PE": _contract(s, "PE")}
        for s in strikes
    }


def _view(spot: float = 25000.0) -> MarketView:
    return MarketView(
        direction=Direction.NEUTRAL,
        confidence=1.0,
        underlying="NIFTY",
        spot_price=spot,
        bar_timestamp=datetime(2026, 11, 28, 15, 30),
    )


@pytest.fixture(scope="module", autouse=True)
def _plugins_loaded():
    discover_plugins(force=True)


def _resolve(cls, **params):
    """Plugin intent -> first three legs as {side,type: strike} (bridge seam)."""
    strategy = cls(**params)
    intent = strategy.build_opening_intent(_view())
    assert intent is not None
    built = MultiLegStructure(name=strategy.name).build(
        view=_view(),
        strikes=[ATM],
        chain=_chain(),
        expiry=EXPIRY,
        strategy_name=strategy.name,
        legs=intent["legs"],
        snap_policy=intent.get("snap_policy"),
    )
    strikes = {(r["side"], r["option_type"]): r["strike"] for r in built.metadata["legs"]}
    return intent, built, strikes


# ---------------------------------------------------------------------------
# iron_fly
# ---------------------------------------------------------------------------


def test_iron_fly_is_registered_and_conformant():
    cls = get_strategy("iron_fly")
    result = conformance_errors(cls)
    assert result.errors == [], result.errors


def test_iron_fly_default_plan_is_atm_straddle_plus_wings():
    _, built, strikes = _resolve(get_strategy("iron_fly"))
    assert len(built.legs) == 4
    assert strikes == {
        ("SELL", "CE"): "25000",
        ("SELL", "PE"): "25000",
        ("BUY", "CE"): "25300",
        ("BUY", "PE"): "24700",
    }
    assert [leg.side for leg in built.legs] == ["SELL", "SELL", "BUY", "BUY"]


def test_iron_fly_geometry_follows_params_not_constants():
    _, _, strikes = _resolve(
        get_strategy("iron_fly"), short_offset_points=50, wing_width_points=200
    )
    assert strikes == {
        ("SELL", "CE"): "25050",
        ("SELL", "PE"): "24950",
        ("BUY", "CE"): "25250",
        ("BUY", "PE"): "24750",
    }


def test_iron_fly_declares_defined_risk_within_the_ceiling():
    spec = get_strategy("iron_fly").execution_spec()
    plan = spec.exit_plan
    assert plan.structure_capped is True
    # 300 points × 75 lot = ₹22,500, inside config/risk_limits.yaml's ₹25,000.
    assert plan.max_loss_inr == pytest.approx(22_500.0)
    assert plan.max_loss_inr <= 25_000.0
    assert plan.take_profit_pct == pytest.approx(0.5)


def test_iron_fly_intent_carries_plan_and_snap_policy():
    strategy = get_strategy("iron_fly")(snap_policy="nearest")
    intent = strategy.build_opening_intent(_view())
    assert intent["structure"] == "iron_fly"
    assert intent["snap_policy"] == "nearest"
    assert len(intent["legs"]) == 4
    assert intent["legs"][2]["offset_points"] == 300


# ---------------------------------------------------------------------------
# iron_condor
# ---------------------------------------------------------------------------


def test_iron_condor_is_registered_and_conformant():
    cls = get_strategy("iron_condor")
    result = conformance_errors(cls)
    assert result.errors == [], result.errors


def test_iron_condor_sells_otm_and_buys_wings():
    _, built, strikes = _resolve(get_strategy("iron_condor"))
    assert len(built.legs) == 4
    assert strikes == {
        ("SELL", "CE"): "25100",
        ("SELL", "PE"): "24900",
        ("BUY", "CE"): "25400",
        ("BUY", "PE"): "24600",
    }


def test_iron_condor_is_not_the_old_naked_straddle():
    """The approximation sold a straddle with no wings — that must be gone."""
    strategy = get_strategy("iron_condor")()
    intent = strategy.build_opening_intent(_view())
    sides = [leg["side"] for leg in intent["legs"]]
    assert sides.count("BUY") == 2, "wings are missing — back to undefined risk"
    assert strategy.opening_structure["structure"] == "iron_condor"
    assert strategy.execution_spec().exit_plan.structure_capped is True


def test_iron_condor_geometry_follows_params():
    _, _, strikes = _resolve(
        get_strategy("iron_condor"), short_offset_points=0, wing_width_points=150
    )
    # offset 0 collapses the body to ATM: a fly, from the condor's params.
    assert strikes[("SELL", "CE")] == "25000"
    assert strikes[("BUY", "CE")] == "25150"


# ---------------------------------------------------------------------------
# Entitlement (paper must permit both, live must not)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["iron_fly", "iron_condor"])
def test_paper_entitlement_permits_defined_risk_multi_leg(name):
    from backtest.risk_limits import load_risk_limits

    limits = load_risk_limits()
    assert name in limits.permitted_structures("paper")
    assert name not in limits.permitted_structures("live")
