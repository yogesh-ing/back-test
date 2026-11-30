"""The cumulative risk budget (ADR-01 step 3).

The rule under test: **risk is summed from the open book on every check.**
No counter, no reservation ledger to drift — so a structure that fails to close
still counts, and a restart rebuilds the same number.

These tests use a hand-written book (a list), then prove the same arithmetic
against a real paper broker holding real structures.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from backtest.options.execution_gate import RESEARCH_STRUCTURES
from backtest.options.paper_trading import (
    FakeQuoteProvider,
    OptionPaperBroker,
    StructurePosition,
)
from backtest.options.risk_budget import (
    POOL_DEFINED,
    POOL_UNDEFINED,
    REASON_EXPIRY_CONCENTRATION,
    REASON_POOL_EXHAUSTED,
    REASON_UNATTRIBUTED,
    OpenRisk,
    RiskBudget,
    open_risk_from_structure,
)
from backtest.options.structures import LongStraddle
from backtest.plugins import discover_plugins
from backtest.risk_limits import PortfolioBudget
from backtest.simulator.fees import CommissionCalculator
from backtest.strategy.intent import Direction, MarketView
from backtest.instruments.option import OptionContract

EXPIRY = date(2026, 12, 3)
OTHER_EXPIRY = date(2026, 12, 10)
ATM = Decimal("25000")
CONDOR_RISK = 22_500.0


@pytest.fixture(scope="module", autouse=True)
def _plugins_loaded():
    discover_plugins(force=True)


def _budget(mode: str = "enforce", in_flight: float = 150_000.0) -> PortfolioBudget:
    return PortfolioBudget(
        max_loss_in_flight_inr=in_flight,
        max_structures_per_expiry=4,
        defined_risk_pct=100.0,
        undefined_risk_pct=40.0,
        mode=mode,
    )


def _open(
    structure_type: str = "iron_condor",
    *,
    expiry: date = EXPIRY,
    declared: float | None = CONDOR_RISK,
    defined: bool = True,
    underlying: str = "NIFTY",
    structure_id: str = "",
) -> OpenRisk:
    return OpenRisk(
        structure_type=structure_type,
        underlying=underlying,
        expiry=expiry,
        declared_max_loss_inr=declared,
        is_defined_risk=defined,
        structure_id=structure_id or structure_type,
    )


def _budget_over(open_structures, mode: str = "enforce", in_flight: float = 150_000.0):
    return RiskBudget(_budget(mode, in_flight), book=lambda: list(open_structures))


def _check(budget: RiskBudget, **overrides):
    kwargs = dict(
        structure_type="iron_condor",
        underlying="NIFTY",
        expiry=EXPIRY,
        declared_max_loss_inr=CONDOR_RISK,
        is_defined_risk=True,
    )
    kwargs.update(overrides)
    return budget.check_opening(**kwargs)


# ---------------------------------------------------------------------------
# Capacity
# ---------------------------------------------------------------------------


def test_an_empty_book_allows_the_first_structure():
    decision = _check(_budget_over([]))

    assert decision.allowed is True
    assert decision.refused is False
    assert decision.pool == POOL_DEFINED
    assert decision.reserved_inr == CONDOR_RISK
    assert decision.pool_limit_inr == 150_000.0
    assert decision.remaining_inr == 150_000.0


def test_the_pool_is_exhausted_at_the_limit_not_before():
    # The opening goes into a fresh expiry so this measures the POOL, not the
    # per-expiry cap (a separate rule with its own test).
    # 5 × 22,500 = 112,500 used + 22,500 requested = 135,000 → fits.
    # 6 × 22,500 = 135,000 used + 22,500 requested = 157,500 → does not.
    fresh = date(2026, 12, 17)
    five = [_open(expiry=EXPIRY if i < 4 else OTHER_EXPIRY) for i in range(5)]
    assert _check(_budget_over(five), expiry=fresh).allowed is True

    six = [_open(expiry=EXPIRY if i < 4 else OTHER_EXPIRY) for i in range(6)]
    decision = _check(_budget_over(six), expiry=fresh)

    assert decision.blocked is True
    assert REASON_POOL_EXHAUSTED in decision.reasons
    assert "defined pool" in " ".join(decision.notes)
    notes = " ".join(decision.notes)
    assert "₹135,000 used" in notes and "₹22,500 requested" in notes
    assert "₹150,000 limit" in notes, "a refusal must name the numbers behind it"


def test_the_unattributed_are_counted_but_not_priced():
    """A legacy row with no declared number must not read as riskless silence."""
    book = [_open(declared=None, structure_id="legacy-1")]

    decision = _check(_budget_over(book))
    summary = _budget_over(book).summarise()

    assert decision.observed["unpriced_open"] == 1
    assert summary["unattributed"] == ["legacy-1"]
    assert summary["defined"]["used_inr"] == 0.0


# ---------------------------------------------------------------------------
# Two pools
# ---------------------------------------------------------------------------


def test_defined_and_undefined_do_not_consume_each_others_room():
    # 135,000 of the 150,000 defined pool, spread so the per-expiry cap (a
    # different rule, tested separately) cannot be what refuses this.
    defined_book = [
        _open(expiry=EXPIRY if i < 4 else OTHER_EXPIRY) for i in range(6)
    ]

    undefined = _check(
        _budget_over(defined_book),
        expiry=date(2026, 12, 17),
        structure_type="short_straddle",
        declared_max_loss_inr=None,
        is_defined_risk=False,
        fallback_reserve_inr=50_000.0,
    )

    assert undefined.allowed is True
    assert undefined.pool == POOL_UNDEFINED
    assert undefined.pool_limit_inr == 60_000.0, "40 % of 150,000"
    assert undefined.pool_used_inr == 0.0


def test_the_undefined_pool_has_its_own_ceiling():
    book = [_open(declared=50_000.0, defined=False, structure_id="straddle-1")]

    decision = _check(
        _budget_over(book),
        structure_type="short_straddle",
        declared_max_loss_inr=None,
        is_defined_risk=False,
        fallback_reserve_inr=50_000.0,
    )

    assert decision.blocked is True
    assert REASON_POOL_EXHAUSTED in decision.reasons
    assert decision.pool == POOL_UNDEFINED


def test_an_unpriced_undefined_opening_is_said_out_loud():
    decision = _check(
        _budget_over([]),
        structure_type="short_straddle",
        declared_max_loss_inr=None,
        is_defined_risk=False,
    )

    assert decision.allowed is True
    assert decision.reserved_inr == 0.0
    assert any("not priced in the pool" in note for note in decision.notes)


# ---------------------------------------------------------------------------
# Refusals that are about correctness
# ---------------------------------------------------------------------------


def test_a_defined_structure_without_a_number_is_refused():
    """Not guessed, not defaulted to zero — refused."""
    decision = _check(_budget_over([]), declared_max_loss_inr=None)

    assert decision.blocked is True
    assert REASON_UNATTRIBUTED in decision.reasons
    assert any("rather than guessing" in note for note in decision.notes)


def test_concentration_in_one_expiry_is_refused_even_with_pool_room():
    book = [_open() for _ in range(4)]  # 4 open in one expiry = the cap

    decision = _check(_budget_over(book))

    assert decision.blocked is True
    assert REASON_EXPIRY_CONCENTRATION in decision.reasons
    assert decision.observed["same_expiry_open"] == 4
    assert decision.remaining_inr > 0, "room in the pool, but not in the expiry"


def test_a_different_expiry_has_its_own_slot():
    book = [_open(expiry=OTHER_EXPIRY) for _ in range(4)]

    assert _check(_budget_over(book)).allowed is True


def test_a_different_underlying_does_not_count_towards_the_expiry_cap():
    book = [
        OpenRisk(
            structure_type="iron_condor",
            underlying="BANKNIFTY",
            expiry=EXPIRY,
            declared_max_loss_inr=CONDOR_RISK,
            is_defined_risk=True,
            structure_id=f"bnf-{i}",
        )
        for i in range(4)
    ]

    decision = _check(_budget_over(book))

    assert decision.allowed is True
    assert decision.observed["same_expiry_open"] == 0


# ---------------------------------------------------------------------------
# Modes and off
# ---------------------------------------------------------------------------


def test_shadow_records_every_refusal_and_blocks_none():
    book = [_open() for _ in range(4)]

    decision = _check(_budget_over(book, mode="shadow"))

    assert decision.allowed is True
    assert decision.refused is True
    assert REASON_EXPIRY_CONCENTRATION in decision.reasons
    assert any("shadow" in note for note in decision.notes)
    assert decision.as_dict()["blocked"] is False


def test_off_mode_does_nothing_at_all():
    decision = _check(_budget_over([_open() for _ in range(9)], mode="off"))

    assert decision.allowed is True
    assert decision.refused is False
    assert decision.mode == "off"


def test_no_budget_configured_is_not_a_refusal():
    decision = _check(RiskBudget(None))

    assert decision.allowed is True
    assert any("no portfolio budget" in note for note in decision.notes)


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------


def test_summary_reports_pools_and_concentration():
    book = [_open(), _open(expiry=OTHER_EXPIRY), _open(declared=50_000.0, defined=False)]

    summary = _budget_over(book).summarise()

    assert summary["configured"] is True
    assert summary["open_structures"] == 3
    assert summary["defined"]["used_inr"] == 2 * CONDOR_RISK
    assert summary["defined"]["remaining_inr"] == 150_000.0 - 2 * CONDOR_RISK
    assert summary["undefined"]["used_inr"] == 50_000.0
    assert summary["undefined"]["remaining_inr"] == 10_000.0
    assert summary["per_expiry"][f"NIFTY|{EXPIRY}"] == 2
    assert summary["per_expiry"][f"NIFTY|{OTHER_EXPIRY}"] == 1


# ---------------------------------------------------------------------------
# Against a real book
# ---------------------------------------------------------------------------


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


def _declared_intent(declared=Decimal("22500")):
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


def _book_two_structures(broker: OptionPaperBroker) -> None:
    for _ in range(2):
        intent = _declared_intent()
        provider = FakeQuoteProvider(default_price=0.0)
        for leg in intent.legs:
            provider.set_price(leg.instrument_token, 100.0 if leg.side == "SELL" else 30.0)
        broker.execute_structure(intent, provider)


def test_the_budget_reads_a_real_broker_book():
    broker = _broker()
    _book_two_structures(broker)

    budget = RiskBudget.from_broker(broker, _budget())
    summary = budget.summarise()

    assert summary["open_structures"] == 2
    assert summary["defined"]["used_inr"] == 2 * CONDOR_RISK
    assert summary["unattributed"] == []


def test_a_real_book_exhausts_the_pool_by_arithmetic_alone():
    broker = _broker()
    _book_two_structures(broker)  # 45,000 used of a 50,000 pool

    tight = RiskBudget.from_broker(broker, _budget(in_flight=50_000.0))
    decision = tight.check_opening(
        structure_type="iron_condor",
        underlying="NIFTY",
        expiry=EXPIRY,
        declared_max_loss_inr=CONDOR_RISK,
        is_defined_risk=True,
    )

    assert decision.blocked is True
    assert REASON_POOL_EXHAUSTED in decision.reasons
    assert decision.pool_used_inr == 2 * CONDOR_RISK
    assert decision.pool_limit_inr == 50_000.0


def test_closing_a_structure_releases_its_room():
    """The ratchet bug: a cap that never releases would silently halt trading."""
    broker = _broker()
    _book_two_structures(broker)
    tight = RiskBudget.from_broker(broker, _budget(in_flight=50_000.0))

    structure_id = broker.get_open_structures()[0].structure_id
    provider = FakeQuoteProvider(default_price=0.0)
    for position in broker._positions.values():
        provider.set_price(position.instrument_token, 50.0)
    broker.close_structure(structure_id, provider)

    decision = tight.check_opening(
        structure_type="iron_condor",
        underlying="NIFTY",
        expiry=EXPIRY,
        declared_max_loss_inr=CONDOR_RISK,
        is_defined_risk=True,
    )

    assert decision.pool_used_inr == CONDOR_RISK, "one structure left, one reservation"
    assert decision.allowed is True, "room came back when the structure closed"


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


def test_the_adapter_tolerates_a_bare_structure():
    bare = StructurePosition(
        structure_id="s-1",
        structure_type="short_straddle",
        strategy_name="short_straddle",
        underlying="nifty",
        expiry=EXPIRY,
        legs=[],
        declared_max_loss_inr=None,
        is_defined_risk=False,
    )

    risk = open_risk_from_structure(bare)

    assert risk.underlying == "NIFTY"
    assert risk.is_defined_risk is False
    assert risk.pool == POOL_UNDEFINED
    assert risk.priced is False
