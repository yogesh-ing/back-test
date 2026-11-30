"""Margin is what is at risk, not what is long the market (ADR-01 step 4).

The old number summed sell-side notional, which reported ~₹1,05,000 for an iron
condor that risks ₹22,500 — and, worse, reported ₹0 for a debit structure and
nothing meaningful for a credit. Every exposure cap computed on it was fiction.

The new rule: a defined-risk structure reserves its **declared** worst-case
loss; anything without one falls back to notional, in a *separate* bucket so
the gap stays visible. These tests pin the arithmetic and the release path.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from backtest.instruments.option import OptionContract
from backtest.options.execution_gate import RESEARCH_STRUCTURES
from backtest.options.paper_trading import FakeQuoteProvider, OptionPaperBroker
from backtest.options.structures import LongStraddle, ShortStraddle
from backtest.plugins import discover_plugins
from backtest.simulator.fees import CommissionCalculator
from backtest.strategy.intent import Direction, MarketView

EXPIRY = date(2026, 12, 3)
ATM = Decimal("25000")
DECLARED = Decimal("22500")
#: SELL legs at 100 with a lot of 75 → the old notional figure for 2 short legs.
SHORT_NOTIONAL = Decimal("15000")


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


def _book(broker: OptionPaperBroker, intent) -> None:
    provider = FakeQuoteProvider(default_price=0.0)
    for leg in intent.legs:
        provider.set_price(leg.instrument_token, 100.0 if leg.side == "SELL" else 30.0)
    broker.execute_structure(intent, provider)


def _defined_intent(declared=DECLARED):
    base = LongStraddle().build(
        view=_view(), strikes=[ATM], chain=_chain(), expiry=EXPIRY, strategy_name="long_straddle"
    )
    return type(base)(
        view=base.view,
        structure_type=base.structure_type,
        legs=base.legs,
        expiry=base.expiry,
        strategy_name=base.strategy_name,
        declared_max_loss_inr=declared,
        is_defined_risk=True,
        metadata=base.metadata,
    )


def _undefined_intent():
    """A short straddle: two sold legs, no declared cap, capped only by a stop."""
    return ShortStraddle().build(
        view=_view(), strikes=[ATM], chain=_chain(), expiry=EXPIRY, strategy_name="short_straddle"
    )


# ---------------------------------------------------------------------------
# The number itself
# ---------------------------------------------------------------------------


def test_a_defined_risk_structure_reserves_its_declared_loss():
    broker = _broker()
    _book(broker, _defined_intent())

    assert broker.total_margin_used == DECLARED
    assert broker.margin_breakdown()["reserved"] == DECLARED
    assert broker.margin_breakdown()["notional"] == Decimal("0")


def test_a_short_straddle_still_falls_back_to_notional():
    """No margin model exists for naked risk — the old number is honest *there*."""
    broker = _broker()
    _book(broker, _undefined_intent())

    breakdown = broker.margin_breakdown()

    assert broker.total_margin_used == SHORT_NOTIONAL
    assert breakdown["reserved"] == Decimal("0")
    assert breakdown["notional"] == SHORT_NOTIONAL


def test_the_two_kinds_add_up():
    broker = _broker()
    _book(broker, _defined_intent())
    _book(broker, _undefined_intent())

    breakdown = broker.margin_breakdown()

    assert breakdown["reserved"] == DECLARED
    assert breakdown["notional"] == SHORT_NOTIONAL
    assert breakdown["total"] == DECLARED + SHORT_NOTIONAL
    assert broker.total_margin_used == breakdown["total"]


def test_the_breakdown_always_sums_to_the_total():
    broker = _broker()
    _book(broker, _defined_intent())
    _book(broker, _undefined_intent())

    breakdown = broker.margin_breakdown()

    assert (
        breakdown["reserved"] + breakdown["notional"] + breakdown["unattributed"]
        == breakdown["total"]
    )


def test_margin_is_a_decimal():
    broker = _broker()
    _book(broker, _defined_intent())

    assert isinstance(broker.total_margin_used, Decimal)


# ---------------------------------------------------------------------------
# The gap stays visible
# ---------------------------------------------------------------------------


def test_a_defined_structure_with_no_declared_number_is_reported_separately():
    """A pre-ADR-01 row: defined-risk, no number. Its notional must not be
    laundered into `reserved`, or the gap looks like coverage."""
    broker = _broker()
    _book(broker, _undefined_intent())  # has sold legs, declares nothing
    broker.get_open_structures()[0].is_defined_risk = True  # legacy default

    breakdown = broker.margin_breakdown()

    assert breakdown["reserved"] == Decimal("0")
    assert breakdown["unattributed"] == SHORT_NOTIONAL
    assert breakdown["total"] == SHORT_NOTIONAL


# ---------------------------------------------------------------------------
# Release
# ---------------------------------------------------------------------------


def test_closing_a_structure_releases_its_reservation():
    broker = _broker()
    _book(broker, _defined_intent())
    _book(broker, _undefined_intent())
    assert broker.total_margin_used == DECLARED + SHORT_NOTIONAL

    provider = FakeQuoteProvider(default_price=0.0)
    for position in broker._positions.values():
        provider.set_price(position.instrument_token, 50.0)
    defined_id = broker.get_open_structures()[0].structure_id
    broker.close_structure(defined_id, provider)

    breakdown = broker.margin_breakdown()

    assert breakdown["reserved"] == Decimal("0")
    assert breakdown["notional"] == SHORT_NOTIONAL
    assert broker.total_margin_used == SHORT_NOTIONAL, "the ratchet, released"


def test_an_empty_book_uses_no_margin():
    assert _broker().total_margin_used == Decimal("0")


def test_a_refused_entry_leaves_margin_untouched():
    broker = _broker()
    intent = _defined_intent()
    provider = FakeQuoteProvider(default_price=0.0)
    for leg in intent.legs:
        provider.set_price(leg.instrument_token, 100.0 if leg.side == "SELL" else 30.0)
    provider.set_price(intent.legs[0].instrument_token, 0.0)

    with pytest.raises(Exception):
        broker.execute_structure(intent, provider)

    assert broker.total_margin_used == Decimal("0")
