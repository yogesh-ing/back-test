"""ADR-01 step 5, end to end: the two paths that can open a trade.

Both now ask one question of one gate over one book. These tests drive the
*real* entry paths rather than the gate, because the merge gate for this slice
is behavioural: "the fifth structure in one expiry is refused, and the UI and
the engine reach the same verdict".
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from backtest.forward.options_bridge import OptionsBridge
from backtest.options.execution_gate import PreTradeRiskGate
from backtest.options.quote_providers import (
    SyntheticChainGenerator,
    SyntheticQuoteProvider,
)
from backtest.options.risk_budget import REASON_EXPIRY_CONCENTRATION, REASON_UNATTRIBUTED
from backtest.risk_limits import PortfolioBudget, RiskLimits, load_risk_limits
from backtest.strategy.intent import Direction, MarketView

EXPRESSION = {
    "expression_version": 2,
    "type": {"BULLISH": {"structure": "long_call", "strike_selection": "atm"}},
    "quantity": 1,
    # Declared on purpose: enforce mode charges the budget the structure's own
    # worst case, so every enforceable strategy must state one (see
    # test_a_stop_only_plan_is_refused_when_enforcing below).
    # A strict ExitPlan needs exactly one hard stop form AND, to be chargeable
    # to the budget, a declared max_loss_inr.
    "exit": {
        "stop_loss_pct": 0.30,
        "max_loss_inr": 15000,
        "signal_flip": True,
        "min_days_to_expiry": None,
        # BUG-02's per-day entry budget (reentries + 1) would otherwise stop the
        # fourth entry before the risk budget ever got a say.
        "max_reentries_per_day": 10,
    },
}

STOP_ONLY_EXPRESSION = {
    **EXPRESSION,
    "exit": {"stop_loss_pct": 0.30, "signal_flip": True, "min_days_to_expiry": None},
}


def _limits(mode: str = "enforce", per_expiry: int = 4) -> RiskLimits:
    base = load_risk_limits()
    return replace(
        base,
        portfolio=PortfolioBudget(
            max_loss_in_flight_inr=1_000_000.0,
            max_structures_per_expiry=per_expiry,
            defined_risk_pct=100.0,
            undefined_risk_pct=40.0,
            mode=mode,
        ),
    )


def _provider():
    return SyntheticQuoteProvider(SyntheticChainGenerator())


def _bridge(expression=None, *, mode="enforce", broker=None, account_book=None) -> OptionsBridge:
    return OptionsBridge(
        capital=1_000_000.0,
        expression=EXPRESSION if expression is None else expression,
        quote_provider=_provider(),
        option_broker=broker,
        account_book=account_book,
        risk_gate=PreTradeRiskGate(_limits(mode), mode="paper"),
    )


def _view(minute: int, direction=Direction.BULLISH) -> MarketView:
    return MarketView(
        direction=direction,
        confidence=0.9,
        underlying="NIFTY",
        spot_price=24800.0,
        bar_timestamp=datetime(2026, 11, 27, 10, 0) + timedelta(minutes=5 * minute),
    )


def _enter(bridge: OptionsBridge, minute: int, structure: str = "long_call"):
    return bridge.on_intent(
        {"structure": structure, "strike_selection": "atm"}, _view(minute), "t"
    )


# ---------------------------------------------------------------------------
# Engine path
# ---------------------------------------------------------------------------


def test_the_bridge_attaches_its_book_to_the_gate():
    bridge = _bridge()

    assert bridge.risk_gate._open_structures is not None
    assert bridge.risk_gate.budget_summary()["open_structures"] == 0


def test_one_runner_holds_one_structure():
    """A runner is single-position; concurrency is *across* runners.

    Recorded as a test because it defines what the budget can aggregate: a
    second concurrent structure needs a second bridge, and the aggregate only
    binds when those bridges share an account (the next test).
    """
    bridge = _bridge()

    assert not _enter(bridge, 0).get("rejected")
    assert _enter(bridge, 1) is None, "a runner with an open structure stays silent"
    assert len(bridge.option_broker.get_open_structures()) == 1


def test_the_fifth_runner_on_one_account_is_refused():
    """Four strategies open; the fifth is refused on the shared book."""
    first = _bridge()
    shared = first.option_broker
    assert not _enter(first, 0).get("rejected")

    for index in range(1, 4):
        runner = _bridge(broker=shared)
        assert not _enter(runner, index).get("rejected"), index

    assert len(shared.get_open_structures()) == 4

    fifth = _bridge(broker=shared)
    result = _enter(fifth, 4)

    assert result is not None
    assert result.get("rejected") is True
    combined = f"{result.get('code', '')} {result.get('reason', '')}"
    assert REASON_EXPIRY_CONCENTRATION in combined
    assert len(shared.get_open_structures()) == 4, "a refusal books nothing"


def test_a_shadow_account_keeps_trading():
    first = _bridge(mode="shadow")
    shared = first.option_broker
    assert not _enter(first, 0).get("rejected")

    gates = [first.risk_gate]
    for index in range(1, 5):
        runner = _bridge(mode="shadow", broker=shared)
        gates.append(runner.risk_gate)
        assert not _enter(runner, index).get("rejected"), index

    assert len(shared.get_open_structures()) == 5
    assert gates[-1].last_reservation.refused is True
    assert gates[-1].last_reservation.blocked is False


def test_a_stop_only_plan_is_refused_when_enforcing():
    """The requirement enforcement imposes on strategies, pinned as a test.

    A stop-based ExitPlan states no ``max_loss_inr``, so the booked structure
    cannot declare its worst case. Enforce mode refuses that rather than
    reserving zero — an unpriced risk is not a small one. Shadow mode records
    it as RISK_UNATTRIBUTED and lets it through.
    """
    enforcing = _bridge(STOP_ONLY_EXPRESSION, mode="enforce")
    first = _enter(enforcing, 0)

    assert first.get("rejected") is True
    assert REASON_UNATTRIBUTED in f"{first.get('code', '')} {first.get('reason', '')}"

    shadowing = _bridge(STOP_ONLY_EXPRESSION, mode="shadow")
    assert not _enter(shadowing, 0).get("rejected")


def test_separate_runners_share_one_account_budget():
    """The finding-2 fix: aggregation across runners, not just across bridges.

    Each runner keeps its own broker and its own capital — nothing is pooled —
    but they report into one account book, so the budget sees the account. This
    is the configuration a real paper deployment runs, and it was impossible
    before: a per-runner budget could only ever count one structure.
    """
    from backtest.options.account_book import AccountBook

    account = AccountBook("paper-shared")
    runners = []
    for index in range(4):
        runner = _bridge(account_book=account)
        account.register(runner.option_broker, runner_id=f"runner-{index}")
        assert not _enter(runner, index).get("rejected"), index
        runners.append(runner)

    assert len(account.brokers()) == 4, "four separate brokers ..."
    assert len(account.get_open_structures()) == 4, "... one account"

    fifth = _bridge(account_book=account)
    result = _enter(fifth, 5)

    assert result.get("rejected") is True
    assert REASON_EXPIRY_CONCENTRATION in f"{result.get('code', '')} {result.get('reason', '')}"
    assert len(account.get_open_structures()) == 4

    # ... and the numbers behind it are account-wide, not runner-wide.
    summary = fifth.risk_gate.budget_summary()
    assert summary["open_structures"] == 4
    assert summary["defined"]["used_inr"] == 4 * 15_000.0


def test_a_runner_without_an_account_book_stays_local():
    """Opt-in, so existing runners and tests keep their current semantics."""
    runner = _bridge()

    assert runner.account_book is None
    assert not _enter(runner, 0).get("rejected")
    assert runner.risk_gate.budget_summary()["open_structures"] == 1


# ---------------------------------------------------------------------------
# Dashboard path — the same book, the same question
# ---------------------------------------------------------------------------


@pytest.fixture()
def client(monkeypatch):
    """A dashboard whose gate enforces (the shipped default is shadow)."""
    monkeypatch.setenv("OPTIONS_PERSISTENCE", "off")
    monkeypatch.setattr(
        "backtest.risk_limits.load_risk_limits", lambda *args, **kwargs: _limits()
    )

    from backtest.web.app import create_app
    from backtest.web.options_api import reset_option_state

    reset_option_state()
    app = create_app(source="synthetic")
    app.config["TESTING"] = True
    yield app.test_client()
    reset_option_state()


def _manual_entry(client):
    return client.post(
        "/api/options/trade", json={"structure_type": "long_call", "quantity": 1}
    )


def test_the_dashboard_refuses_the_fifth_entry_with_the_engine_code(client):
    from backtest.web.options_api import get_option_broker

    for index in range(4):
        response = _manual_entry(client)
        assert response.status_code == 201, (index, response.get_json())

    fifth = _manual_entry(client)

    assert fifth.status_code == 400
    body = fifth.get_json()
    assert body["rejected"] is True
    assert REASON_EXPIRY_CONCENTRATION in body["error"]

    # ... and the engine's gate, asked the same question over the same book,
    # gives the same answer. This is the parity merge gate.
    broker = get_option_broker()
    gate = PreTradeRiskGate(_limits(), mode="paper")
    gate.attach_book(broker)
    expiry = broker.get_open_structures()[0].expiry

    from backtest.options.execution_gate import StructureNotAllowedError

    with pytest.raises(StructureNotAllowedError) as excinfo:
        gate.check_opening(
            "long_call",
            underlying="NIFTY",
            expiry=expiry,
            declared_max_loss_inr=15_000.0,
            is_defined_risk=True,
        )

    assert excinfo.value.reason == REASON_EXPIRY_CONCENTRATION
    assert str(excinfo.value.reason) in body["error"]


def test_a_manual_entry_declares_what_it_pays(client):
    """A debit's worst case IS the premium, so the booked structure carries it.

    Without this, every manual entry would be RISK_UNATTRIBUTED forever and the
    aggregate would have nothing to sum.
    """
    from backtest.web.options_api import get_option_broker

    assert _manual_entry(client).status_code == 201

    structure = get_option_broker().get_open_structures()[0]
    assert structure.declared_max_loss_inr is not None
    assert structure.declared_max_loss_inr > 0
    assert structure.is_defined_risk is True
    assert get_option_broker().margin_breakdown()["reserved"] > 0
