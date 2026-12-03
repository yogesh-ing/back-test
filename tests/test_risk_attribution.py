"""A booked structure carries the risk it was authorised for (ADR-01 step 2).

The risk budget (step 3) sums declared worst-case loss over the open book. That
is only possible if the number survives the whole journey:

    strategy ExitPlan -> intent -> booked structure -> database -> restart

Each hop is a place the number can be silently dropped, defaulted to zero, or
reset to "defined risk" on a naked structure. These tests walk the hops:
the builder describes itself, the bridge attaches the declared figure scaled by
the lots actually sent, the broker records both, and persistence round-trips
them without a migration.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from backtest.db.config import DEFAULT_CONFIG_PATH
from backtest.db.manager import DatabaseManager
from backtest.db.models import TradeStructure
from backtest.instruments.option import OptionContract
from backtest.options.paper_trading import (
    FakeQuoteProvider,
    OptionPaperBroker,
    StructurePosition,
)
from backtest.options.persistence import StructurePersistence
from backtest.options.structures import LongStraddle, ShortStraddle
from backtest.plugins import discover_plugins
from backtest.simulator.fees import CommissionCalculator
from backtest.strategy.intent import Direction, MarketView
from backtest.options.execution_gate import RESEARCH_STRUCTURES

EXPIRY = date(2026, 12, 3)
ATM = Decimal("25000")
DECLARED = Decimal("22500")


@pytest.fixture(scope="module", autouse=True)
def _plugins_loaded():
    discover_plugins(force=True)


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


def _short_straddle():
    return ShortStraddle().build(
        view=_view(),
        strikes=[ATM],
        chain=_chain(),
        expiry=EXPIRY,
        strategy_name="short_straddle",
    )


def _defined_intent():
    """A 2-leg defined-risk debit structure, declared at ₹22,500."""
    base = LongStraddle().build(
        view=_view(),
        strikes=[ATM],
        chain=_chain(),
        expiry=EXPIRY,
        strategy_name="long_straddle",
    )
    return type(base)(
        view=base.view,
        structure_type=base.structure_type,
        legs=base.legs,
        expiry=base.expiry,
        strategy_name=base.strategy_name,
        declared_max_loss_inr=DECLARED,
        is_defined_risk=True,
        metadata=base.metadata,
    )


# ---------------------------------------------------------------------------
# The builder describes itself
# ---------------------------------------------------------------------------


def test_undefined_risk_structure_says_so_on_its_intent():
    """A short straddle is capped by a stop, not by construction — pool B."""
    intent = _short_straddle()

    assert intent.is_defined_risk is False


def test_defined_risk_structure_says_so_on_its_intent():
    intent = LongStraddle().build(
        view=_view(), strikes=[ATM], chain=_chain(), expiry=EXPIRY,
        strategy_name="long_straddle",
    )

    assert intent.is_defined_risk is True


# ---------------------------------------------------------------------------
# The broker records what it booked
# ---------------------------------------------------------------------------


def test_booking_records_the_declared_loss_and_the_class():
    intent = _defined_intent()
    broker = _broker()

    broker.execute_structure(intent, _provider(intent))

    structure = broker.get_open_structures()[0]
    assert structure.declared_max_loss_inr == 22_500.0
    assert structure.is_defined_risk is True


def test_an_intent_that_declares_nothing_books_none_not_zero():
    """Zero would read as "riskless" and quietly bypass every cap."""
    intent = _short_straddle()
    broker = _broker()

    broker.execute_structure(intent, _provider(intent))

    structure = broker.get_open_structures()[0]
    assert structure.declared_max_loss_inr is None
    assert structure.is_defined_risk is False


def test_a_refused_entry_records_nothing():
    intent = _defined_intent()
    broker = _broker()
    provider = _provider(intent)
    provider.set_price(intent.legs[0].instrument_token, 0.0)

    with pytest.raises(Exception):
        broker.execute_structure(intent, provider)

    assert broker.get_open_structures() == []


# ---------------------------------------------------------------------------
# Scaling must not lose it
# ---------------------------------------------------------------------------


def test_quantity_scaling_preserves_the_risk_fields():
    """A 3-lot structure risks 3x; scaling rebuilds the intent, so it must carry
    both fields through rather than silently resetting to the defaults."""
    from backtest.forward.options_bridge import OptionsBridge

    intent = _defined_intent()
    scaled = OptionsBridge._scale_intent(intent, 3)

    assert scaled.declared_max_loss_inr == DECLARED
    assert scaled.is_defined_risk is True
    assert all(leg.quantity == Decimal("3") for leg in scaled.legs)


# ---------------------------------------------------------------------------
# Persistence round-trip (no migration: stored with the legs)
# ---------------------------------------------------------------------------


def _persistence(tmp_path, name: str = "risk.db") -> StructurePersistence:
    """A fresh manager over the same file — a restart, not a new database."""
    manager = DatabaseManager.from_env(
        path=str(DEFAULT_CONFIG_PATH),
        profile="testing",
        url=f"sqlite:///{tmp_path / name}",
    )
    manager.connect()
    p = StructurePersistence(manager)
    p.ensure_schema()
    return p


@pytest.fixture()
def persistence(tmp_path):
    return _persistence(tmp_path)


def _structure(declared=22_500.0, defined=True) -> StructurePosition:
    return StructurePosition(
        structure_id="struct-risk-1",
        structure_type="iron_condor",
        strategy_name="iron_condor",
        underlying="NIFTY",
        expiry=EXPIRY,
        legs=[],
        declared_max_loss_inr=declared,
        is_defined_risk=defined,
    )


def test_persistence_round_trips_the_risk_fields(persistence):
    persistence.save_open(_structure())

    loaded = persistence._to_structure(persistence.get_row("struct-risk-1"))

    assert loaded.declared_max_loss_inr == 22_500.0
    assert loaded.is_defined_risk is True


def test_persistence_round_trips_an_undefined_structure_with_no_number(persistence):
    persistence.save_open(_structure(declared=None, defined=False))

    loaded = persistence._to_structure(persistence.get_row("struct-risk-1"))

    assert loaded.declared_max_loss_inr is None
    assert loaded.is_defined_risk is False


def test_a_row_written_before_this_change_still_loads(persistence):
    """Legacy rows carry no "risk" key. They must load as 'unknown risk,
    defined by default' — never crash, never invent a number."""
    persistence.save_open(_structure())
    with persistence.manager.session() as session:
        row = session.get(TradeStructure, "struct-risk-1")
        row.legs = {"items": []}  # the shape written before ADR-01 step 2
        session.add(row)

    loaded = persistence._to_structure(persistence.get_row("struct-risk-1"))

    assert loaded.declared_max_loss_inr is None
    assert loaded.is_defined_risk is True


def test_risk_survives_a_restart(tmp_path):
    """The budget is rebuilt from the book after a restart — so the numbers
    must come back off the database, not out of the process that wrote them."""
    first = _persistence(tmp_path)
    first.save_open(_structure())

    second = _persistence(tmp_path)  # new manager, same file: a restart

    loaded = second._to_structure(second.get_row("struct-risk-1"))
    assert loaded.declared_max_loss_inr == 22_500.0
    assert loaded.is_defined_risk is True
    assert loaded.expiry == EXPIRY
