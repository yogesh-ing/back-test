"""Parameterised single-expiry multi-leg structures (2-4 legs).

Covers the builder that serves ``iron_fly`` / ``iron_condor`` / ``multi_leg``:
strike resolution from a declared plan (points and percent), chain-gap
snapping, leg ordering/sides, and the refusals that keep a wrong geometry from
becoming a real position.

No engine, no broker, no DB: a nested two-sided chain and a ``MarketView`` are
enough to prove the leg maths.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from backtest.instruments.option import OptionContract
from backtest.options.structures import (
    LegPlan,
    MultiLegStructure,
    create_structure,
)
from backtest.strategy.intent import Direction, MarketView

EXPIRY = date(2026, 12, 3)


def _contract(strike: int, option_type: str, lot_size: int = 75) -> OptionContract:
    return OptionContract(
        instrument_token=f"TOK-{strike}-{option_type}",
        trading_symbol=f"NIFTY{EXPIRY.strftime('%y%m')}{strike}{option_type}",
        underlying="NIFTY",
        expiry=EXPIRY,
        strike=Decimal(strike),
        option_type=option_type,
        lot_size=lot_size,
        metadata={},
    )


def _chain(strikes: list[int]) -> dict[Decimal, dict[str, OptionContract]]:
    """Two-sided chain {strike: {"CE": c, "PE": c}} — the shape the bridge builds."""
    return {
        Decimal(strike): {
            "CE": _contract(strike, "CE"),
            "PE": _contract(strike, "PE"),
        }
        for strike in strikes
    }


def _view(spot: float = 25000.0) -> MarketView:
    return MarketView(
        direction=Direction.NEUTRAL,
        confidence=1.0,
        underlying="NIFTY",
        spot_price=spot,
        bar_timestamp=datetime(2026, 11, 28, 15, 30),
    )


def _ladder(center: int = 25000, step: int = 50, each_side: int = 20) -> list[int]:
    return [center + i * step for i in range(-each_side, each_side + 1)]


IRON_FLY_LEGS = [
    {"side": "SELL", "option_type": "CE", "offset_points": 0},
    {"side": "SELL", "option_type": "PE", "offset_points": 0},
    {"side": "BUY", "option_type": "CE", "offset_points": 300},
    {"side": "BUY", "option_type": "PE", "offset_points": -300},
]

IRON_CONDOR_LEGS = [
    {"side": "SELL", "option_type": "CE", "offset_points": 100},
    {"side": "SELL", "option_type": "PE", "offset_points": -100},
    {"side": "BUY", "option_type": "CE", "offset_points": 500},
    {"side": "BUY", "option_type": "PE", "offset_points": -500},
]


def _build(legs, chain=None, *, strikes=None, name="iron_fly", **kwargs):
    return MultiLegStructure(name=name).build(
        view=_view(),
        strikes=strikes if strikes is not None else [Decimal("25000")],
        chain=chain if chain is not None else _chain(_ladder()),
        expiry=EXPIRY,
        strategy_name="test",
        legs=legs,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# LegPlan
# ---------------------------------------------------------------------------


def test_leg_plan_is_frozen_and_uppercases():
    plan = LegPlan(side="sell", option_type="ce", offset_points=0)
    assert plan.side == "SELL" and plan.option_type == "CE"
    with pytest.raises(Exception):
        plan.side = "BUY"  # type: ignore[misc]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"side": "HOLD", "option_type": "CE", "offset_points": 0},
        {"side": "SELL", "option_type": "XX", "offset_points": 0},
        {"side": "SELL", "option_type": "CE"},  # no offset at all
        {
            "side": "SELL",
            "option_type": "CE",
            "offset_points": 0,
            "offset_pct": 0,
        },  # both offsets
        {"side": "SELL", "option_type": "CE", "offset_points": 0, "quantity": 0},
        {"side": "SELL", "option_type": "CE", "offset_points": 0, "snap": "sideways"},
        {"side": "SELL", "option_type": "CE", "offset_points": "abc"},
    ],
)
def test_leg_plan_refuses_bad_input(kwargs):
    with pytest.raises(ValueError):
        LegPlan(**kwargs)


def test_leg_plan_from_mapping_accepts_type_alias_and_rejects_unknown_keys():
    plan = LegPlan.from_mapping({"side": "buy", "type": "pe", "offset_points": -200})
    assert (plan.side, plan.option_type) == ("BUY", "PE")
    assert plan.target_strike(Decimal("25000")) == Decimal("24800")
    with pytest.raises(ValueError):
        LegPlan.from_mapping({"side": "BUY", "type": "CE", "strike": 25000})


def test_leg_plan_pct_offset_targets_percent_of_atm():
    plan = LegPlan(side="SELL", option_type="CE", offset_pct=Decimal("1.2"))
    assert plan.target_strike(Decimal("25000")) == Decimal("25300.0")


# ---------------------------------------------------------------------------
# Strike resolution
# ---------------------------------------------------------------------------


def test_iron_fly_resolves_four_legs_at_declared_offsets():
    intent = _build(IRON_FLY_LEGS)
    assert intent.structure_type == "iron_fly"
    assert len(intent.legs) == 4
    by_key = {
        (record["side"], record["option_type"]): record["strike"]
        for record in intent.metadata["legs"]
    }
    assert by_key == {
        ("SELL", "CE"): "25000",
        ("SELL", "PE"): "25000",
        ("BUY", "CE"): "25300",
        ("BUY", "PE"): "24700",
    }
    assert intent.metadata["option_type"] == "BOTH"
    assert intent.metadata["atm_strike"] == "25000"


def test_iron_condor_resolves_sold_strangle_and_wings():
    intent = _build(IRON_CONDOR_LEGS, name="iron_condor")
    strikes = {(r["side"], r["option_type"]): r["strike"] for r in intent.metadata["legs"]}
    assert strikes == {
        ("SELL", "CE"): "25100",
        ("SELL", "PE"): "24900",
        ("BUY", "CE"): "25500",
        ("BUY", "PE"): "24500",
    }
    assert [leg.side for leg in intent.legs] == ["SELL", "SELL", "BUY", "BUY"]
    assert {leg.trading_symbol[-2:] for leg in intent.legs} == {"CE", "PE"}


def test_three_leg_structure_is_supported():
    legs = [
        {"side": "SELL", "option_type": "CE", "offset_points": 0},
        {"side": "SELL", "option_type": "PE", "offset_points": 0},
        {"side": "BUY", "option_type": "CE", "offset_points": 400},
    ]
    intent = _build(legs, name="multi_leg")
    assert len(intent.legs) == 3
    assert intent.metadata["legs"][2]["strike"] == "25400"


def test_percent_offsets_resolve_against_atm():
    legs = [dict(leg) for leg in IRON_CONDOR_LEGS]
    legs[0] = {"side": "SELL", "option_type": "CE", "offset_pct": 0.4}  # 25100
    legs[1] = {"side": "SELL", "option_type": "PE", "offset_pct": -0.4}  # 24900
    intent = _build(legs, name="iron_condor")
    strikes = [r["strike"] for r in intent.metadata["legs"]]
    assert strikes[:2] == ["25100", "24900"]


def test_atm_falls_back_to_nearest_chain_strike_when_no_strike_passed():
    intent = MultiLegStructure(name="iron_condor").build(
        view=_view(spot=25024.0),
        strikes=[],
        chain=_chain(_ladder()),
        expiry=EXPIRY,
        legs=IRON_CONDOR_LEGS,
    )
    assert intent.metadata["atm_strike"] == "25000"


def test_quantity_flows_into_every_leg_and_duplicates_are_refused():
    legs = [dict(leg, quantity=2) for leg in IRON_FLY_LEGS]
    intent = _build(legs)
    assert {leg.quantity for leg in intent.legs} == {2}

    duplicated = [
        {"side": "SELL", "option_type": "CE", "offset_points": 0},
        {"side": "SELL", "option_type": "CE", "offset_points": 0},
        {"side": "BUY", "option_type": "CE", "offset_points": 300},
    ]
    with pytest.raises(ValueError, match="duplicate leg"):
        _build(duplicated, name="multi_leg")


# ---------------------------------------------------------------------------
# Chain gaps: snap policy
# ---------------------------------------------------------------------------


def test_outer_snap_never_tightens_a_wing():
    """Chain has 25320 but not 25300 — the bought wing must sit further out."""
    ladder = [s for s in _ladder() if s != 25300]
    intent = _build(IRON_FLY_LEGS, chain=_chain(ladder))
    wing = [r for r in intent.metadata["legs"] if (r["side"], r["option_type"]) == ("BUY", "CE")][0]
    assert wing["strike"] == "25350"
    assert wing["snap_used"] == "outer"


def test_nearest_snap_takes_the_closest_strike_either_side():
    ladder = [s for s in _ladder() if s != 25300]
    intent = _build(IRON_FLY_LEGS, chain=_chain(ladder), snap_policy="nearest")
    wing = [r for r in intent.metadata["legs"] if (r["side"], r["option_type"]) == ("BUY", "CE")][0]
    assert wing["strike"] == "25250"  # 50 below target beats 50 above → lower wins


def test_inner_snap_stays_inside_the_target():
    ladder = [s for s in _ladder() if s != 25300]
    legs = [dict(leg) for leg in IRON_FLY_LEGS]
    legs[2]["snap"] = "inner"
    intent = _build(legs, chain=_chain(ladder))
    wing = [r for r in intent.metadata["legs"] if (r["side"], r["option_type"]) == ("BUY", "CE")][0]
    assert wing["strike"] == "25250"


def test_wing_beyond_the_chain_is_refused_not_shrunk():
    thin = _chain([25000, 25050, 25100])  # nothing at ±300
    with pytest.raises(ValueError, match="no strike at or beyond"):
        _build(IRON_FLY_LEGS, chain=thin)


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


def test_builder_has_no_hidden_defaults():
    with pytest.raises(ValueError, match="no leg plan"):
        MultiLegStructure(name="iron_fly").build(
            view=_view(), strikes=[Decimal("25000")], chain=_chain(_ladder()), expiry=EXPIRY
        )


@pytest.mark.parametrize(
    "legs",
    [
        [],
        [{"side": "SELL", "option_type": "CE", "offset_points": 0}],
        IRON_FLY_LEGS + IRON_FLY_LEGS,
    ],
)
def test_leg_count_outside_two_to_four_is_refused(legs):
    with pytest.raises(ValueError):
        _build(legs, name="multi_leg")


def test_flat_chain_is_refused():
    flat = {Decimal("25000"): _contract(25000, "CE")}
    with pytest.raises(ValueError):
        _build(IRON_FLY_LEGS, chain=flat)


def test_invalid_snap_policy_is_refused():
    with pytest.raises(ValueError, match="snap_policy"):
        _build(IRON_FLY_LEGS, snap_policy="sideways")


# ---------------------------------------------------------------------------
# Factory wiring
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["iron_fly", "iron_condor", "multi_leg"])
def test_factory_returns_parameterised_builder(name):
    structure = create_structure(name)
    assert isinstance(structure, MultiLegStructure)
    assert structure.name == name
    assert structure.default_legs == ()  # no geometry baked in


def test_declared_legs_override_builder_default():
    builder = MultiLegStructure(
        name="iron_fly",
        default_legs=[{"side": "SELL", "option_type": "CE", "offset_points": 0},
                      {"side": "SELL", "option_type": "PE", "offset_points": 0},
                      {"side": "BUY", "option_type": "CE", "offset_points": 100},
                      {"side": "BUY", "option_type": "PE", "offset_points": -100}],
    )
    intent = builder.build(
        view=_view(),
        strikes=[Decimal("25000")],
        chain=_chain(_ladder()),
        expiry=EXPIRY,
        legs=IRON_FLY_LEGS,  # explicit plan wins over the default
    )
    assert intent.metadata["legs"][2]["strike"] == "25300"
