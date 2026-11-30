"""The broker position surface (ADR-03, slice B2.1.a).

Reconciliation needs the venue's own view of what is held. This slice adds that
surface and — more importantly — the distinction the whole ADR rests on:

    "I could not ask"  → BrokerPositionUnavailable (UNVERIFIED)
    "I asked, nothing" → []                        (evidence)

A broker that collapses those two into an empty list would reconcile a real
position out of existence, so the default implementation refuses.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from backtest.brokers.base import (
    BrokerOrderBase,
    BrokerPosition,
    BrokerPositionUnavailable,
)
from backtest.brokers.mock import MockBroker
from backtest.brokers.mstock import MStockBroker, _position_from_row
from backtest.instruments.option import OptionContract
from backtest.options.execution_gate import RESEARCH_STRUCTURES
from backtest.options.live_trading import LiveOptionBrokerAdapter
from backtest.options.paper_trading import FakeQuoteProvider, OptionPaperBroker
from backtest.options.structures import LongStraddle, ShortStraddle
from backtest.plugins import discover_plugins
from backtest.simulator.fees import CommissionCalculator
from backtest.strategy.intent import Direction, MarketView

EXPIRY = date(2026, 12, 3)
ATM = Decimal("25000")


@pytest.fixture(scope="module", autouse=True)
def _plugins_loaded():
    discover_plugins(force=True)


# ---------------------------------------------------------------------------
# The contract itself
# ---------------------------------------------------------------------------


def test_signed_quantity_is_the_point():
    long_pos = BrokerPosition("NIFTY24DEC25000CE", 75, 100.0)
    short_pos = BrokerPosition("NIFTY24DEC25000CE", -75, 100.0)

    assert long_pos.is_long and not long_pos.is_short
    assert short_pos.is_short and not short_pos.is_long
    assert long_pos.net_quantity != short_pos.net_quantity, "sign carries the direction"


def test_a_broker_without_the_surface_refuses():
    """The base default: a venue that never implemented it must say so."""

    class _Venue:
        broker_name = "orders-only-venue"

    with pytest.raises(BrokerPositionUnavailable) as excinfo:
        BrokerOrderBase.get_positions(_Venue())

    assert "orders-only-venue" in str(excinfo.value)
    assert "UNVERIFIED" in str(excinfo.value), "the consequence is in the message"


def test_the_dry_run_venue_answers_with_nothing():
    """Distinguishable from the refusal above: it *can* answer."""
    assert MockBroker().get_positions() == []


# ---------------------------------------------------------------------------
# Paper broker — the venue view over our own book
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


def _book(broker: OptionPaperBroker, intent) -> None:
    provider = FakeQuoteProvider(default_price=0.0)
    for leg in intent.legs:
        provider.set_price(leg.instrument_token, 100.0 if leg.side == "SELL" else 30.0)
    broker.execute_structure(intent, provider)


def _long_straddle():
    return LongStraddle().build(
        view=_view(), strikes=[ATM], chain=_chain(), expiry=EXPIRY, strategy_name="long_straddle"
    )


def _short_straddle():
    return ShortStraddle().build(
        view=_view(), strikes=[ATM], chain=_chain(), expiry=EXPIRY, strategy_name="short_straddle"
    )


def test_a_paper_book_reports_its_legs_signed():
    broker = _broker()
    _book(broker, _long_straddle())

    positions = broker.get_positions()

    assert len(positions) == 2
    assert all(p.net_quantity == 75 for p in positions), "bought legs are positive"
    assert all(p.product == "PAPER" for p in positions)
    assert all(p.average_price == pytest.approx(30.0) for p in positions)


def test_sold_legs_report_negative():
    broker = _broker()
    _book(broker, _short_straddle())

    positions = broker.get_positions()

    assert len(positions) == 2
    assert all(p.net_quantity == -75 for p in positions)


def test_one_contract_is_netted_across_structures():
    """A real venue nets by contract; the structure book keeps the detail."""
    broker = _broker()
    _book(broker, _long_straddle())   # +75 CE, +75 PE
    _book(broker, _short_straddle())  # -75 CE, -75 PE

    assert broker.get_positions() == [], "flat net is flat, not four rows"


def test_closed_positions_are_not_reported():
    broker = _broker()
    _book(broker, _long_straddle())

    provider = FakeQuoteProvider(default_price=0.0)
    for position in broker._positions.values():
        provider.set_price(position.instrument_token, 50.0)
    broker.close_structure(broker.get_open_structures()[0].structure_id, provider)

    assert broker.get_positions() == []


def test_an_empty_paper_book_is_empty():
    assert _broker().get_positions() == []


# ---------------------------------------------------------------------------
# mStock — lenient parsing, and one signal for every failure
# ---------------------------------------------------------------------------


class _FakeMStock(MStockBroker):
    """Inherits the real ``get_positions``; fakes only the HTTP edges."""

    def __init__(self, payload=None, error: Exception | None = None):
        self._payload = payload
        self._error = error

    def _require_session(self) -> str:
        if self._error is not None and not isinstance(self._payload, (list, dict)):
            raise self._error
        return "token"

    def _request(self, method, path, token, form=None, json_body=None):  # noqa: ANN001
        if self._error is not None:
            raise self._error
        self.last_path = path
        return self._payload


def test_mstock_reads_a_position_list():
    venue = _FakeMStock(
        payload=[
            {
                "tradingsymbol": "NIFTY24DEC25000CE",
                "netqty": "-75",
                "avgnetprice": "112.5",
                "product": "NRML",
                "exchange": "NFO",
                "segment": "OPT",
            }
        ]
    )

    positions = venue.get_positions()

    assert positions == [
        BrokerPosition("NIFTY24DEC25000CE", -75, 112.5, "NRML", "NFO", "OPT")
    ]
    assert venue.last_path == MStockBroker.positions_path


def test_mstock_accepts_the_data_envelope():
    venue = _FakeMStock(
        payload={"data": [{"trading_symbol": "X", "net_quantity": 75, "average_price": 10.0}]}
    )

    assert venue.get_positions()[0].net_quantity == 75


def test_a_malformed_row_is_skipped_never_zeroed():
    """Zeroing would read as "flat" and reconcile a real position away."""
    assert _position_from_row({"tradingsymbol": "X"}) is None
    assert _position_from_row({"netqty": 75}) is None
    assert _position_from_row({"tradingsymbol": "X", "netqty": "not-a-number"}) is None
    assert _position_from_row({"tradingsymbol": "X", "netqty": 0}) is not None, (
        "an explicit zero is a real answer and must survive"
    )


def test_mstock_reports_unavailable_rather_than_empty_on_a_bad_payload():
    with pytest.raises(BrokerPositionUnavailable):
        _FakeMStock(payload="not-a-list").get_positions()


def test_mstock_reports_unavailable_when_the_venue_errors():
    with pytest.raises(BrokerPositionUnavailable) as excinfo:
        _FakeMStock(payload=None, error=RuntimeError("502 from venue")).get_positions()

    assert "502 from venue" in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, RuntimeError), "the cause is not swallowed"


# ---------------------------------------------------------------------------
# Live adapter — delegates, or refuses
# ---------------------------------------------------------------------------


def _adapter(gateway) -> LiveOptionBrokerAdapter:
    adapter = LiveOptionBrokerAdapter.__new__(LiveOptionBrokerAdapter)
    adapter.trader = SimpleNamespace(broker=gateway)
    return adapter


def test_the_live_adapter_delegates_to_the_gateway():
    expected = [BrokerPosition("X", 75, 10.0)]
    adapter = _adapter(SimpleNamespace(get_positions=lambda: expected))

    assert adapter.get_positions() == expected


def test_the_live_adapter_refuses_when_the_gateway_cannot_answer():
    adapter = _adapter(SimpleNamespace())

    with pytest.raises(BrokerPositionUnavailable):
        adapter.get_positions()
