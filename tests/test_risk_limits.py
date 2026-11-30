"""Phase 0 — Layer-1 risk limits rulebook (Plan v2.1 §7.1, Gap #4).

The file is the Risk Gate's rulebook: loaded once, validated, fail-closed.
Enforcement itself is Phase 1; here we pin loading semantics.
"""

from __future__ import annotations

import re
import textwrap

import pytest

from backtest.risk_limits import RiskLimitsError, load_risk_limits

VALID = textwrap.dedent(
    """
    schema_version: 1
    per_trade_max_loss_inr: 5000
    per_runner:
      max_lots_per_trade: 10
      max_order_value_inr: 200000
    entitlement:
      paper: [long_call, long_put, bull_call_spread]
      live: [long_call]
    kill_switch:
      engaged_on_boot: false
    """
)


def _write(tmp_path, body: str):
    path = tmp_path / "risk_limits.yaml"
    path.write_text(body)
    return path


def test_loads_shipped_config():
    limits = load_risk_limits()  # config/risk_limits.yaml in the repo
    assert limits.per_trade_max_loss_inr > 0
    assert "long_call" in limits.permitted_structures("paper")
    assert limits.permitted_structures("no-such-mode") == frozenset()  # permits nothing
    assert len(limits.sha256) == 64


def test_valid_file_round_trip(tmp_path):
    limits = load_risk_limits(_write(tmp_path, VALID))
    assert limits.per_runner_max_lots == 10
    assert limits.permitted_structures("LIVE") == frozenset({"long_call"})
    assert limits.kill_switch_engaged_on_boot is False


def test_missing_file_fails_closed(tmp_path):
    with pytest.raises(RiskLimitsError):
        load_risk_limits(tmp_path / "absent.yaml")


def test_unknown_and_overlapping_keys_refused(tmp_path):
    with pytest.raises(RiskLimitsError, match="unknown"):
        load_risk_limits(_write(tmp_path, VALID + "\nsurprise: 1\n"))
    overlapping = VALID.replace(
        "per_trade_max_loss_inr: 5000",
        "per_trade_max_loss_inr: 5000\ndaily_loss_limit_pct: 0.15",
    )
    with pytest.raises(RiskLimitsError, match="may not set"):
        load_risk_limits(_write(tmp_path, overlapping))


def test_unknown_structure_and_bad_values_refused(tmp_path):
    bad = VALID.replace("[long_call, long_put, bull_call_spread]", "[long_call, moon_landing]")
    with pytest.raises(RiskLimitsError, match="unknown structures"):
        load_risk_limits(_write(tmp_path, bad))
    bad2 = VALID.replace("per_trade_max_loss_inr: 5000", "per_trade_max_loss_inr: -5")
    with pytest.raises(RiskLimitsError):
        load_risk_limits(_write(tmp_path, bad2))


# ---------------------------------------------------------------------------
# Portfolio budget — ADR-01 step 1 (the rulebook, before any enforcement)
# ---------------------------------------------------------------------------

BUDGET = textwrap.dedent(
    """
    portfolio:
      mode: shadow
      max_loss_in_flight_inr: 150000
      max_structures_per_expiry: 4
      pools:
        defined_risk_pct: 100
        undefined_risk_pct: 40
    """
)


def _with_budget(body: str = BUDGET) -> str:
    """VALID plus the portfolio block (appended so both parse orders are exercised)."""
    return VALID + body


class TestPortfolioBudgetLoading:
    def test_shipped_config_declares_the_budget(self):
        limits = load_risk_limits()  # config/risk_limits.yaml in the repo
        budget = limits.portfolio

        assert budget is not None
        assert budget.mode == "shadow", "starts in shadow — nothing refused yet"
        assert budget.max_loss_in_flight_inr == 150_000.0
        assert budget.max_structures_per_expiry == 4

    def test_absent_block_is_no_budget_not_a_zero_budget(self, tmp_path):
        """A file that declares none has nothing to enforce — not a ₹0 budget."""
        limits = load_risk_limits(_write(tmp_path, VALID))

        assert limits.portfolio is None

    def test_pools_are_separate_amounts(self, tmp_path):
        budget = load_risk_limits(_write(tmp_path, _with_budget())).portfolio

        assert budget.pool_inr(is_defined_risk=True) == 150_000.0
        assert budget.pool_inr(is_defined_risk=False) == 60_000.0  # 40 %

    def test_pool_defaults_apply_when_pools_omitted(self, tmp_path):
        body = _with_budget(
            "portfolio:\n  max_loss_in_flight_inr: 100000\n"
            "  max_structures_per_expiry: 2\n"
        )
        budget = load_risk_limits(_write(tmp_path, body)).portfolio

        assert budget.defined_risk_pct == 100.0
        assert budget.undefined_risk_pct == 40.0
        assert budget.mode == "shadow", "mode defaults to the safe end"

    def test_modes_decide_whether_a_breach_bites(self, tmp_path):
        def budget_with(mode: str):
            body = _with_budget(
                "portfolio:\n"
                f"  mode: {mode}\n"
                "  max_loss_in_flight_inr: 100000\n"
                "  max_structures_per_expiry: 2\n"
            )
            return load_risk_limits(_write(tmp_path, body)).portfolio

        off, shadow, enforce = (budget_with(m) for m in ("off", "shadow", "enforce"))

        assert off.enabled is False and off.enforcing is False
        assert shadow.enabled is True and shadow.enforcing is False
        assert enforce.enabled is True and enforce.enforcing is True

    def test_bare_yaml_off_is_read_as_off_not_boolean_false(self, tmp_path):
        """YAML 1.1 turns a bare ``off`` into ``False`` — the loader must cope.

        A reviewer writing ``mode: off`` in the rulebook means "off", and a
        loader that refuses that file (or worse, reads it as something else)
        would make the safest setting the most fragile one.
        """
        body = _with_budget(
            "portfolio:\n  mode: off\n  max_loss_in_flight_inr: 100\n"
            "  max_structures_per_expiry: 2\n"
        )
        budget = load_risk_limits(_write(tmp_path, body)).portfolio

        assert budget.mode == "off"
        assert budget.enabled is False

    def test_bare_yaml_on_is_refused_rather_than_widened(self, tmp_path):
        """``on`` parses as ``True``; there is no mode called "on", and guessing
        one would widen a risk limit by accident — the one direction refused."""
        body = _with_budget(
            "portfolio:\n  mode: on\n  max_loss_in_flight_inr: 100\n"
            "  max_structures_per_expiry: 2\n"
        )
        with pytest.raises(RiskLimitsError, match="quote the value"):
            load_risk_limits(_write(tmp_path, body))

    def test_bad_values_fail_closed(self, tmp_path):
        cases = [
            ("portfolio:\n  max_structures_per_expiry: 2\n", "max_loss_in_flight_inr"),
            ("portfolio:\n  max_loss_in_flight_inr: 0\n  max_structures_per_expiry: 2\n", "> 0"),
            (
                "portfolio:\n  max_loss_in_flight_inr: 100\n"
                "  max_structures_per_expiry: 0\n",
                ">= 1",
            ),
            (
                "portfolio:\n  max_loss_in_flight_inr: 100\n"
                "  max_structures_per_expiry: x\n",
                "integer",
            ),
            (
                "portfolio:\n  mode: strict\n  max_loss_in_flight_inr: 100\n"
                "  max_structures_per_expiry: 2\n",
                "mode must be one of",
            ),
            (
                "portfolio:\n  max_loss_in_flight_inr: 100\n  max_structures_per_expiry: 2\n"
                "  surprise: 1\n",
                "unknown portfolio keys",
            ),
            (
                "portfolio:\n  max_loss_in_flight_inr: 100\n  max_structures_per_expiry: 2\n"
                "  pools:\n    defined_risk_pct: 101\n",
                "(0, 100]",
            ),
            (
                "portfolio:\n  max_loss_in_flight_inr: 100\n  max_structures_per_expiry: 2\n"
                "  pools:\n    undefined_risk_pct: 0\n",
                "(0, 100]",
            ),
            (
                "portfolio:\n  max_loss_in_flight_inr: 100\n  max_structures_per_expiry: 2\n"
                "  pools:\n    surprise_pct: 50\n",
                "unknown portfolio.pools keys",
            ),
        ]
        for body, message in cases:
            with pytest.raises(RiskLimitsError, match=re.escape(message)):
                load_risk_limits(_write(tmp_path, _with_budget(body)))

    def test_a_bad_budget_does_not_disturb_the_other_limits(self, tmp_path):
        """Fail-closed means nothing loads — not 'the rest of the file applies'."""
        body = _with_budget(
            "portfolio:\n  max_loss_in_flight_inr: 100\n  max_structures_per_expiry: 2\n"
            "  polls:\n    defined_risk_pct: 50\n"
        )

        with pytest.raises(RiskLimitsError):
            load_risk_limits(_write(tmp_path, body))


class TestPortfolioBudgetGateWiring:
    def test_shipped_rulebook_still_builds_a_gate(self):
        """The trap ADR-01 §2.2 names: a closed key set that rejects its own file.

        Adding ``portfolio:`` to the YAML without extending ``_TOP_LEVEL_KEYS``
        would make every option runner refuse to spawn. This test fails loudly
        if the two ever drift apart again.
        """
        from backtest.options.execution_gate import PreTradeRiskGate

        gate = PreTradeRiskGate(load_risk_limits(), mode="paper")

        assert gate.limits.portfolio is not None
        assert "iron_condor" in gate.permitted_structures()

    def test_gate_ignores_the_budget_until_enforced(self):
        """Step 1 is the rulebook only — the gate's verdicts must not change."""
        from backtest.options.execution_gate import PreTradeRiskGate

        gate = PreTradeRiskGate(load_risk_limits(), mode="paper")

        gate.check_opening("iron_condor", quantity=1, worst_case_loss_inr=22_500.0)
        with pytest.raises(Exception) as exc:
            gate.check_opening("iron_condor", quantity=1, worst_case_loss_inr=30_000.0)
        assert "per-trade ceiling" in str(exc.value), (
            "still the per-trade check; the portfolio budget is not wired yet"
        )
