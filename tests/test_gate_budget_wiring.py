"""ADR-01 step 5 — the budget is wired, and both paths get one verdict.

Four merge gates, each with a test here or in a sibling file:

* **aggregate refusal** — the fifth structure in one expiry is refused, on the
  engine path (``OptionsBridge``) and on the dashboard path (``/api/options``);
* **room released on close** — ``test_risk_budget.py`` (arithmetic) and here
  through the gate;
* **UI/engine verdict parity** — one book, one question, both paths, same code;
* **rollback suite unchanged** — ``tests/test_multi_leg_atomic_entry.py``.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from backtest.options.execution_gate import (
    PreTradeRiskGate,
    StructureNotAllowedError,
)
from backtest.options.risk_budget import (
    REASON_EXPIRY_CONCENTRATION,
    REASON_POOL_EXHAUSTED,
    RiskBudget,
)
from backtest.risk_limits import PortfolioBudget, RiskLimits, load_risk_limits

EXPIRY = date(2026, 12, 3)


def _limits(mode: str = "enforce", in_flight: float = 1_000_000.0) -> RiskLimits:
    """Real rulebook, with only the budget's mode/size overridden."""
    base = load_risk_limits()
    return replace(
        base,
        portfolio=PortfolioBudget(
            max_loss_in_flight_inr=in_flight,
            max_structures_per_expiry=4,
            defined_risk_pct=100.0,
            undefined_risk_pct=40.0,
            mode=mode,
        ),
    )


class _Risk:
    """A minimal booked structure — the adapter is duck-typed on purpose."""

    def __init__(self, structure_id: str, declared=22_500.0, defined=True):
        self.structure_id = structure_id
        self.structure_type = "iron_condor" if defined else "short_straddle"
        self.underlying = "NIFTY"
        self.expiry = EXPIRY
        self.declared_max_loss_inr = declared
        self.is_defined_risk = defined


class _Book:
    def __init__(self, *structures):
        self.structures = list(structures)

    def get_open_structures(self):
        return list(self.structures)


def _gate(book=None, *, mode="enforce", in_flight=1_000_000.0):
    gate = PreTradeRiskGate(_limits(mode, in_flight), mode="paper")
    if book is not None:
        gate.attach_book(book)
    return gate


def _opening(gate, **overrides):
    kwargs = dict(
        structure_type="iron_condor",
        underlying="NIFTY",
        expiry=EXPIRY,
        declared_max_loss_inr=22_500.0,
        is_defined_risk=True,
    )
    kwargs.update(overrides)
    return gate.check_opening(
        kwargs.pop("structure_type"),
        underlying=kwargs.pop("underlying"),
        expiry=kwargs.pop("expiry"),
        declared_max_loss_inr=kwargs.pop("declared_max_loss_inr"),
        is_defined_risk=kwargs.pop("is_defined_risk"),
        **kwargs,
    )


# ---------------------------------------------------------------------------
# The aggregate, through the gate
# ---------------------------------------------------------------------------


def test_a_gate_with_no_book_skips_the_aggregate():
    """Wiring is additive: every existing construction keeps working."""
    gate = _gate()

    assert _opening(gate) is None
    assert gate.budget_summary() is None
    assert gate.last_reservation is None


def test_the_fifth_structure_in_one_expiry_is_refused():
    gate = _gate(_Book(*[_Risk(f"s{i}") for i in range(4)]))

    with pytest.raises(StructureNotAllowedError) as excinfo:
        _opening(gate)

    assert excinfo.value.reason == REASON_EXPIRY_CONCENTRATION
    assert "4 open + 1 requested" in excinfo.value.detail
    assert gate.last_reservation.refused is True


def test_a_tight_pool_refuses_before_the_expiry_cap():
    book = _Book(_Risk("a"), _Risk("b"))
    gate = _gate(book, in_flight=50_000.0)  # 45,000 used of 50,000

    with pytest.raises(StructureNotAllowedError) as excinfo:
        _opening(gate, expiry=date(2026, 12, 17))

    assert excinfo.value.reason == REASON_POOL_EXHAUSTED
    assert "₹45,000 used" in excinfo.value.detail


def test_shadow_mode_records_the_refusal_and_allows_it():
    gate = _gate(_Book(*[_Risk(f"s{i}") for i in range(4)]), mode="shadow")

    reservation = _opening(gate)

    assert reservation is not None
    assert reservation.refused is True
    assert reservation.blocked is False
    assert gate.last_reservation.reasons == (REASON_EXPIRY_CONCENTRATION,)


def test_closing_a_structure_releases_room_through_the_gate():
    book = _Book(*[_Risk(f"s{i}") for i in range(4)])
    gate = _gate(book)
    with pytest.raises(StructureNotAllowedError):
        _opening(gate)

    book.structures.pop()  # the structure closed

    assert _opening(gate) is not None, "a closed structure must give its slot back"


def test_the_gate_exposes_the_pools_for_the_ui():
    gate = _gate(_Book(_Risk("a"), _Risk("b", defined=False, declared=10_000.0)))

    summary = gate.budget_summary()

    assert summary["open_structures"] == 2
    assert summary["defined"]["used_inr"] == 22_500.0
    assert summary["undefined"]["used_inr"] == 10_000.0


def test_attaching_a_book_that_cannot_be_read_is_an_error():
    with pytest.raises(TypeError):
        _gate().attach_book(object())


def test_an_explicit_budget_survives_attaching_a_book():
    gate = PreTradeRiskGate(
        _limits(), mode="paper", budget=RiskBudget(_limits().portfolio, book=list)
    )
    gate.attach_book(_Book())

    assert gate._budget is not None, "a caller-supplied budget is not clobbered"


# ---------------------------------------------------------------------------
# One question, two call shapes
# ---------------------------------------------------------------------------


def test_intent_shaped_and_number_shaped_callers_agree():
    """`check_intent(intent)` and `check_opening(**fields)` are one decision.

    Shadow mode so both *answer* (enforce would raise on both, which is
    checked in the second half); the comparison is the whole reservation, not
    just the boolean.
    """
    from backtest.strategy.intent import Direction, MarketView

    view = MarketView(
        direction=Direction.NEUTRAL,
        confidence=1.0,
        underlying="NIFTY",
        spot_price=25_000.0,
    )
    book = _Book(*[_Risk(f"s{i}") for i in range(4)])

    class _Intent:
        structure_type = "iron_condor"
        expiry = EXPIRY
        declared_max_loss_inr = Decimal("22500")
        is_defined_risk = True

    intent = _Intent()
    intent.view = view

    shadow_gate = _gate(book, mode="shadow")
    by_intent = shadow_gate.check_intent(intent)
    by_numbers = _opening(shadow_gate)

    assert by_intent.as_dict() == by_numbers.as_dict(), "one decision, two shapes"
    assert by_intent.refused is True

    enforce_gate = _gate(book)
    with pytest.raises(StructureNotAllowedError) as first:
        enforce_gate.check_intent(intent)
    with pytest.raises(StructureNotAllowedError) as second:
        _opening(enforce_gate)

    assert first.value.reason == second.value.reason
    assert first.value.detail == second.value.detail, "the same refusal, word for word"
