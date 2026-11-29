"""The 3-leg member of the multi-leg family: ``broken_wing_butterfly``.

The builder has supported 2–4 legs since it was parameterised; until now only
4-leg plugins used it. This file holds the third-leg proof from the outside:
the plugin declares three legs with a 1-2-1 ratio, the builder resolves them
against the chain, and the paper broker books four lots under one structure.

Geometry is parameterised throughout, so the tests set parameters and assert
on resolved strikes — never on constants copied out of the plugin.
"""

from __future__ import annotations

import pathlib
from datetime import date, datetime
from decimal import Decimal

import pytest

from backtest.instruments.option import OptionContract
from backtest.options.execution_gate import RESEARCH_STRUCTURES
from backtest.options.paper_trading import FakeQuoteProvider, OptionPaperBroker
from backtest.options.structures import create_structure
from backtest.plugins import discover_plugins
from backtest.risk_limits import _KNOWN_STRUCTURES
from backtest.simulator.fees import CommissionCalculator
from backtest.strategy import regime_gate
from backtest.strategy.intent import Direction, MarketView
from backtest.strategy.registry import get_strategy
from backtest.strategy.regime_gate import RegimeLevels

NAME = "broken_wing_butterfly"
EXPIRY = date(2026, 12, 3)


@pytest.fixture(scope="module", autouse=True)
def _plugins_loaded():
    discover_plugins(force=True)


@pytest.fixture(autouse=True)
def _open_gate(monkeypatch):
    """A permissive feed: these tests are about geometry, not the gate."""
    regime_gate.register_levels_provider(
        lambda: RegimeLevels(vix=20.0, trend="range", iv_rv_edge=2.0, source="test")
    )
    yield
    regime_gate.register_levels_provider(None)


def _strategy(**overrides):
    strategy = get_strategy(NAME)()
    for key, value in overrides.items():
        setattr(strategy, key, value)
    return strategy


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


def _view() -> MarketView:
    return MarketView(
        direction=Direction.NEUTRAL,
        confidence=1.0,
        underlying="NIFTY",
        spot_price=25000.0,
        bar_timestamp=datetime(2026, 11, 28, 15, 30),
    )


def _intent(strategy=None):
    strategy = strategy or _strategy()
    plan = strategy.build_opening_intent(_view())
    assert plan is not None
    return create_structure(NAME).build(
        view=_view(),
        strikes=[Decimal("25000")],
        chain=_chain(),
        expiry=EXPIRY,
        strategy_name=NAME,
        legs=plan["legs"],
        snap_policy=plan["snap_policy"],
    )


def _strikes(intent) -> list[tuple[str, str, str]]:
    """(side, option_type, strike) per leg — read off the trading symbol."""
    return [
        (
            leg.side,
            "PE" if leg.trading_symbol.endswith("PE") else "CE",
            leg.trading_symbol[len("NIFTY2512") : -2],
        )
        for leg in intent.legs
    ]


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def test_plugin_is_registered_under_a_known_structure_name():
    strategy = _strategy()

    assert strategy.name == NAME
    assert strategy.opening_structure["structure"] == NAME
    assert NAME in _KNOWN_STRUCTURES
    assert NAME in RESEARCH_STRUCTURES
    assert create_structure(NAME).name == NAME


def test_entitled_for_paper_and_not_for_live():
    config = pathlib.Path(__file__).resolve().parents[1] / "config" / "risk_limits.yaml"
    text = config.read_text()
    paper, live = text.split("  live:", 1)

    assert NAME in paper
    assert NAME not in live, "a new structure must not reach live by accident"


# ---------------------------------------------------------------------------
# Geometry — three legs, 1-2-1
# ---------------------------------------------------------------------------


def test_default_geometry_is_a_three_leg_credit_butterfly():
    intent = _intent()

    assert len(intent.legs) == 3
    assert _strikes(intent) == [
        ("BUY", "CE", "25000"),
        ("SELL", "CE", "25100"),
        ("BUY", "CE", "25400"),
    ]
    # The body carries the 1-2-1 ratio as quantity, never as a duplicate leg.
    body = intent.legs[1]
    assert body.quantity == Decimal("2")
    assert sum(leg.quantity for leg in intent.legs) == Decimal("4")


def test_put_skew_mirrors_every_offset():
    intent = _intent(_strategy(skew_side="put"))

    assert _strikes(intent) == [
        ("BUY", "PE", "25000"),
        ("SELL", "PE", "24900"),
        ("BUY", "PE", "24600"),
    ]


def test_geometry_follows_the_parameters_not_a_ladder():
    intent = _intent(
        _strategy(body_offset_points=50, wing_width_points=200, inner_wing_offset_points=50)
    )

    assert _strikes(intent) == [
        ("BUY", "CE", "24950"),
        ("SELL", "CE", "25050"),
        ("BUY", "CE", "25250"),
    ]


def test_a_leg_plan_is_pure_geometry_and_carries_no_builder_import():
    """Plugins may not reach into ``backtest.options`` — the plan is data."""
    plan = _strategy().leg_plan()

    assert all(set(leg) <= {"side", "option_type", "offset_points", "quantity"} for leg in plan)
    assert len(plan) == 3


# ---------------------------------------------------------------------------
# Refusals — the declared risk number must never be an understatement
# ---------------------------------------------------------------------------


def test_an_unbroken_wing_is_refused():
    """``wing == body + inner`` is a plain fly: no break, no credit."""
    strategy = _strategy(
        body_offset_points=100, wing_width_points=100, inner_wing_offset_points=0
    )

    with pytest.raises(ValueError, match="no break"):
        strategy.leg_plan()


def test_a_wing_inside_the_body_is_refused():
    strategy = _strategy(
        body_offset_points=100, wing_width_points=50, inner_wing_offset_points=0
    )

    with pytest.raises(ValueError, match="no break"):
        strategy.leg_plan()


def test_geometry_that_would_exceed_the_declared_ceiling_is_refused():
    """The param bounds already cap this at 300 pts; the guard is the belt."""
    strategy = _strategy(
        body_offset_points=50, wing_width_points=400, inner_wing_offset_points=0
    )

    with pytest.raises(ValueError, match="exceeds the declared"):
        strategy.leg_plan()


def test_an_unknown_skew_is_refused():
    with pytest.raises(ValueError, match="skew_side must be one of"):
        _strategy(skew_side="diagonal").leg_plan()


def test_declared_risk_is_the_worst_case_the_bounds_allow():
    exit_plan = _strategy().execution["exit"]

    assert exit_plan["structure_capped"] is True
    assert exit_plan["max_loss_inr"] == 22_500.0
    assert exit_plan["take_profit_pct"] == 0.5
    # The default geometry risks far less than the ceiling it declares.
    assert _strategy()._risk_points(300, 0, 100) == 200
    assert _strategy()._risk_points(350, 0, 50) == 300
    assert _strategy()._risk_points(100, 0, 100) == 0, "a plain fly risks nothing"


# ---------------------------------------------------------------------------
# The paper book sees four lots, one structure
# ---------------------------------------------------------------------------


def _broker() -> OptionPaperBroker:
    return OptionPaperBroker(
        capital=1_000_000.0,
        slippage_pct=0.0,
        commission_per_lot=0.0,
        fee_calculator=CommissionCalculator.for_broker("mstock"),
        allowed_structures=RESEARCH_STRUCTURES,
    )


def _provider(intent):
    provider = FakeQuoteProvider(default_price=0.0)
    for leg in intent.legs:
        provider.set_price(leg.instrument_token, 100.0 if leg.side == "SELL" else 30.0)
    return provider


def test_paper_broker_books_three_legs_as_one_credit_structure():
    intent = _intent()
    broker = _broker()
    before = broker.available_cash

    broker.execute_structure(intent, _provider(intent))

    structures = broker.get_open_structures()
    assert len(structures) == 1
    structure = structures[0]
    assert structure.structure_type == NAME
    assert len(structure.legs) == 3
    # 2 sold lots at 100 vs 2 bought lots at 30 → a net credit, so cash rises.
    assert structure.total_entry_cost < 0
    assert broker.available_cash == before - structure.total_entry_cost - structure.statutory_fees
    assert broker.total_statutory_fees_paid == structure.statutory_fees
    assert len(broker._positions) == 3
    assert sum(p.quantity for p in broker._positions.values()) == 4
