"""Position reconciliation, the pure part (ADR-03, slice B2.1.b-1).

The rules under test are the ADR's, not the code's convenience:

* a mismatch is *reported*, never repaired;
* an unreachable venue is ``unverified`` — never ``matched``, never an exception
  into the caller;
* quantities are compared **signed**, because a long 75 read as a short 75 is a
  disagreement, not agreement.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

from backtest.brokers.base import BrokerPosition, BrokerPositionUnavailable
from backtest.options.reconciliation import (
    MISSING_AT_BROKER,
    QUANTITY_MISMATCH,
    SOURCE_BOOT,
    STATUS_DISCREPANCY,
    STATUS_MATCHED,
    STATUS_UNVERIFIED,
    UNKNOWN_AT_BROKER,
    InternalLeg,
    classify,
    internal_legs_from_structures,
    reconcile,
)

NOW = datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc)


class _Venue:
    def __init__(self, positions=None, error: Exception | None = None):
        self._positions = positions or []
        self._error = error

    def get_positions(self):
        if self._error is not None:
            raise self._error
        return self._positions


# ---------------------------------------------------------------------------
# Agreement and disagreement
# ---------------------------------------------------------------------------


def test_two_flat_books_agree():
    report = classify([], [], source=SOURCE_BOOT, now=NOW)

    assert report.status == STATUS_MATCHED
    assert report.ok is True
    assert report.verified is True


def test_matching_quantities_and_signs_agree():
    report = classify(
        [BrokerPosition("A", 75), BrokerPosition("B", -75)],
        [InternalLeg("A", 75), InternalLeg("B", -75)],
        now=NOW,
    )

    assert report.status == STATUS_MATCHED
    assert report.matched == ("A", "B")


def test_a_flipped_sign_is_a_disagreement():
    """Comparing magnitudes would bless a long read as a short."""
    report = classify([BrokerPosition("A", -75)], [InternalLeg("A", 75)], now=NOW)

    assert report.status == STATUS_DISCREPANCY
    assert report.discrepancies[0].kind == QUANTITY_MISMATCH
    assert report.discrepancies[0].broker_quantity == -75
    assert report.discrepancies[0].internal_quantity == 75


def test_a_position_the_venue_does_not_have():
    report = classify([], [InternalLeg("A", 75, structure_id="s1")], now=NOW)

    assert report.status == STATUS_DISCREPANCY
    discrepancy = report.discrepancies[0]
    assert discrepancy.kind == MISSING_AT_BROKER
    assert discrepancy.structure_id == "s1"
    assert "venue reports nothing" in discrepancy.describe()


def test_a_position_the_platform_cannot_explain():
    report = classify([BrokerPosition("ORPHAN", 75)], [], now=NOW)

    assert report.status == STATUS_DISCREPANCY
    assert report.unknown_at_broker[0].kind == UNKNOWN_AT_BROKER
    assert report.unknown_at_broker[0].broker_quantity == 75


def test_a_zero_venue_line_is_not_an_orphan():
    report = classify([BrokerPosition("A", 0)], [], now=NOW)

    assert report.status == STATUS_MATCHED


def test_both_books_can_be_wrong_at_once():
    report = classify(
        [BrokerPosition("A", 75), BrokerPosition("ORPHAN", 75)],
        [InternalLeg("A", 75), InternalLeg("GONE", 75)],
        now=NOW,
    )

    assert [d.kind for d in report.discrepancies] == [
        MISSING_AT_BROKER,
        UNKNOWN_AT_BROKER,
    ]
    assert report.matched == ("A",)
    assert report.unknown_at_broker[0].symbol == "ORPHAN"


# ---------------------------------------------------------------------------
# "Could not ask" is never "agreed"
# ---------------------------------------------------------------------------


def test_an_unreachable_venue_is_unverified_not_matched():
    report = reconcile(
        _Venue(error=BrokerPositionUnavailable("gateway not authenticated")),
        [],
        source=SOURCE_BOOT,
        now=NOW,
    )

    assert report.status == STATUS_UNVERIFIED
    assert report.verified is False
    assert report.ok is False, "an empty book plus no answer is not evidence"
    assert "not authenticated" in report.unverified_reason


def test_an_unexpected_exception_does_not_escape():
    """Reconciliation must never be the thing that kills the trading loop."""
    report = reconcile(_Venue(error=RuntimeError("kaboom")), [InternalLeg("A", 75)], now=NOW)

    assert report.status == STATUS_UNVERIFIED
    assert "kaboom" in report.unverified_reason


def test_a_venue_that_answers_flat_is_verified():
    report = reconcile(_Venue([]), [], now=NOW)

    assert report.status == STATUS_MATCHED
    assert report.verified is True


# ---------------------------------------------------------------------------
# Our own view
# ---------------------------------------------------------------------------


class _Leg:
    def __init__(self, symbol, side, quantity, status="OPEN"):
        self.trading_symbol = symbol
        self.side = side
        self.total_quantity = quantity
        self.status = status


class _Structure:
    def __init__(self, structure_id, *legs):
        self.structure_id = structure_id
        self.legs = list(legs)


def test_our_view_nets_and_signs_legs():
    structures = [
        _Structure("s1", _Leg("A", "BUY", 75), _Leg("B", "SELL", 75)),
        _Structure("s2", _Leg("A", "SELL", 75)),  # closes s1's A
    ]

    legs = {leg.symbol: leg for leg in internal_legs_from_structures(structures)}

    assert "A" not in legs, "a netted-flat contract is not a position"
    assert legs["B"].net_quantity == -75
    assert legs["B"].structure_id == "s1"


def test_closed_legs_are_ignored():
    structures = [_Structure("s1", _Leg("A", "BUY", 75, status="CLOSED"))]

    assert internal_legs_from_structures(structures) == []


def test_the_report_serialises_for_an_alert():
    report = classify([BrokerPosition("ORPHAN", -75)], [], now=NOW)
    payload = report.to_dict()

    assert payload["status"] == STATUS_DISCREPANCY
    assert payload["discrepancies"][0]["symbol"] == "ORPHAN"
    assert "ORPHAN" in report.summary()
    assert payload["ts_utc"].startswith("2026-11-28T10:00")


# ---------------------------------------------------------------------------
# Against the real paper broker, end to end
# ---------------------------------------------------------------------------


def _paper_broker():
    from backtest.instruments.option import OptionContract
    from backtest.options.execution_gate import RESEARCH_STRUCTURES
    from backtest.options.paper_trading import OptionPaperBroker
    from backtest.simulator.fees import CommissionCalculator

    return OptionPaperBroker(
        capital=1_000_000.0,
        slippage_pct=0.0,
        commission_per_lot=0.0,
        fee_calculator=CommissionCalculator.for_broker("mstock"),
        allowed_structures=RESEARCH_STRUCTURES,
    ), OptionContract


def _book_long_straddle(broker) -> None:
    from backtest.instruments.option import OptionContract
    from backtest.options.paper_trading import FakeQuoteProvider
    from backtest.options.structures import LongStraddle
    from backtest.strategy.intent import Direction, MarketView

    expiry = date(2026, 12, 3)
    atm = Decimal("25000")
    strikes = [25000 + i * 50 for i in range(-20, 21)]

    def contract(strike: int, option_type: str) -> OptionContract:
        return OptionContract(
            instrument_token=f"TOK-{strike}-{option_type}",
            trading_symbol=f"NIFTY{expiry.strftime('%y%m')}{strike}{option_type}",
            underlying="NIFTY",
            expiry=expiry,
            strike=Decimal(strike),
            option_type=option_type,
            lot_size=75,
            metadata={},
        )

    chain = {
        Decimal(strike): {"CE": contract(strike, "CE"), "PE": contract(strike, "PE")}
        for strike in strikes
    }
    view = MarketView(
        direction=Direction.NEUTRAL,
        confidence=1.0,
        underlying="NIFTY",
        spot_price=25000.0,
        bar_timestamp=datetime(2026, 11, 28, 15, 30),
    )
    intent = LongStraddle().build(
        view=view, strikes=[atm], chain=chain, expiry=expiry, strategy_name="long_straddle"
    )
    provider = FakeQuoteProvider(default_price=30.0)
    broker.execute_structure(intent, provider)


def test_the_paper_book_reconciles_against_itself():
    broker, _ = _paper_broker()
    _book_long_straddle(broker)

    report = reconcile(
        broker, internal_legs_from_structures(broker.get_open_structures()), now=NOW
    )

    assert report.status == STATUS_MATCHED, report.summary()
    assert len(report.matched) == 2


def test_forgetting_a_structure_is_caught_as_unknown_at_the_venue():
    """The orphan case: the venue holds legs no internal structure explains."""
    broker, _ = _paper_broker()
    _book_long_straddle(broker)

    report = reconcile(broker, [], now=NOW)

    assert report.status == STATUS_DISCREPANCY
    assert len(report.unknown_at_broker) == 2
    assert report.unknown_at_broker[0].broker_quantity == 75
