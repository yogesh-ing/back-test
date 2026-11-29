"""Atomic entry for a 4-leg mixed-side structure (iron fly / iron condor).

"All legs fill or none do" is the promise. These tests hold the paper book to it
from the outside — no private counters, only what a caller can observe:

* a rejected leg leaves **no positions, no structure, no cash movement, and no
  accrued fees** behind;
* a margin refusal rolls back exactly the same way;
* the happy path books 4 legs under one structure and charges the fee stack once.

The failure paths are the reason this file exists: a half-booked structure is a
position the strategy cannot see and cannot close.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from backtest.instruments.option import OptionContract
from backtest.options.execution_gate import RESEARCH_STRUCTURES
from backtest.options.paper_trading import (
    FakeQuoteProvider,
    InsufficientMarginError,
    OptionPaperBroker,
)
from backtest.options.structures import MultiLegStructure
from backtest.plugins import discover_plugins
from backtest.simulator.fees import CommissionCalculator
from backtest.strategy.intent import Direction, MarketView
from backtest.strategy.registry import get_strategy

EXPIRY = date(2026, 12, 3)
ATM = Decimal("25000")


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


def _iron_fly_intent():
    """The real 4-leg, mixed-side intent: 2 sold legs + 2 bought wings."""
    strategy = get_strategy("iron_fly")()
    plan = strategy.build_opening_intent(_view())
    assert plan is not None
    intent = MultiLegStructure(name="iron_fly").build(
        view=_view(),
        strikes=[ATM],
        chain=_chain(),
        expiry=EXPIRY,
        strategy_name="iron_fly",
        legs=plan["legs"],
    )
    assert len(intent.legs) == 4
    assert {leg.side for leg in intent.legs} == {"BUY", "SELL"}
    return intent


def _debit_intent():
    """A 2-leg DEBIT structure — the only kind that can fail the cash check."""
    from backtest.options.structures import LongStraddle

    return LongStraddle().build(
        view=_view(),
        strikes=[ATM],
        chain=_chain(),
        expiry=EXPIRY,
        strategy_name="atomic-test",
    )


def _broker(capital: float = 1_000_000.0) -> OptionPaperBroker:
    return OptionPaperBroker(
        capital=capital,
        slippage_pct=0.0,
        commission_per_lot=0.0,
        fee_calculator=CommissionCalculator.for_broker("mstock"),
        allowed_structures=RESEARCH_STRUCTURES,
    )


def _provider(intent, *, sell_price: float = 100.0, buy_price: float = 30.0):
    provider = FakeQuoteProvider(default_price=0.0)
    for leg in intent.legs:
        price = sell_price if leg.side == "SELL" else buy_price
        provider.set_price(leg.instrument_token, price)
    return provider


def _snapshot(broker: OptionPaperBroker) -> tuple:
    """Everything a caller can see, so a leak cannot hide in a private field."""
    return (
        broker.available_cash,
        broker.total_statutory_fees_paid,
        len(broker.get_open_structures()),
        len(broker._positions),
    )


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_four_leg_entry_books_one_structure_with_four_legs():
    intent = _iron_fly_intent()
    broker = _broker()
    before = _snapshot(broker)

    positions = broker.execute_structure(intent, _provider(intent))

    assert len(positions) == 4
    structures = broker.get_open_structures()
    assert len(structures) == 1
    structure = structures[0]
    assert structure.structure_type == "iron_fly"
    assert len(structure.legs) == 4
    assert {leg.side for leg in structure.legs} == {"BUY", "SELL"}
    # One cash movement, one fee accrual — the fee stack is charged once.
    # An iron fly collects credit, so cash RISES by (credit − fees) and the
    # structure's own numbers must explain the whole movement.
    assert broker.available_cash == (
        before[0] - structure.total_entry_cost - structure.statutory_fees
    )
    assert structure.total_entry_cost < 0, "iron fly must open as a net credit"
    assert broker.available_cash > before[0]
    assert broker.total_statutory_fees_paid > 0
    assert structure.statutory_fees == broker.total_statutory_fees_paid


# ---------------------------------------------------------------------------
# A rejected leg books nothing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("failed_leg_index", [0, 1, 2, 3])
def test_any_rejected_leg_leaves_the_book_untouched(failed_leg_index):
    """A zero quote on ANY leg (sold or bought) rejects the whole structure."""
    intent = _iron_fly_intent()
    broker = _broker()
    before = _snapshot(broker)

    provider = _provider(intent)
    provider.set_price(intent.legs[failed_leg_index].instrument_token, 0.0)

    with pytest.raises(InsufficientMarginError, match="no live quote"):
        broker.execute_structure(intent, provider)

    assert _snapshot(broker) == before, "a rejected leg mutated the book"
    assert broker.get_open_structures() == []
    assert broker.total_statutory_fees_paid == before[1]


def test_leg_failing_mid_book_does_not_expose_a_half_structure():
    """No structure id, no orphan legs: the interleaved sequence is all-or-nothing."""
    intent = _iron_fly_intent()
    broker = _broker()
    provider = _provider(intent)
    # The third leg (a bought wing) has no quote — the legs before it priced fine.
    provider.set_price(intent.legs[2].instrument_token, 0.0)

    with pytest.raises(InsufficientMarginError):
        broker.execute_structure(intent, provider)

    assert broker.get_open_structures() == []
    assert broker._positions == {}
    assert broker.get_positions_by_structure(intent.metadata.get("structure_id", "")) == []


# ---------------------------------------------------------------------------
# A margin refusal rolls back the fee accrual too
# ---------------------------------------------------------------------------


def test_margin_refusal_does_not_accrue_statutory_fees():
    """Fees are debited with the fill, not with the attempt.

    Regression: the fee stack was added to the book's accumulator before the
    margin check, so a refused entry permanently inflated ``total_equity`` by a
    charge that was never actually paid.

    A debit structure is used because only a debit can fail the cash check — an
    iron fly collects credit and would need no capital at all.
    """
    intent = _debit_intent()
    broker = _broker(capital=1.0)  # cannot fund the premium
    fee_before = broker.total_statutory_fees_paid
    cash_before = broker.available_cash

    with pytest.raises(InsufficientMarginError, match="Need|available"):
        broker.execute_structure(intent, _provider(intent))

    assert broker.total_statutory_fees_paid == fee_before == Decimal("0")
    assert broker.available_cash == cash_before
    assert broker.get_open_structures() == []


def test_retry_after_a_refusal_succeeds_cleanly():
    """The refusal leaves no residue: a funded retry books exactly one structure."""
    intent = _debit_intent()
    broker = _broker(capital=1.0)
    with pytest.raises(InsufficientMarginError):
        broker.execute_structure(intent, _provider(intent))

    broker.available_cash += Decimal("2000000")
    positions = broker.execute_structure(intent, _provider(intent))

    assert len(positions) == 2
    assert len(broker.get_open_structures()) == 1
    assert broker.total_statutory_fees_paid == (
        broker.get_open_structures()[0].statutory_fees
    )
