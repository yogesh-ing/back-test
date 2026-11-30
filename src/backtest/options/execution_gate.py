"""V1 execution whitelist — the gate every option intent must pass before a broker sees it.

PRD `docs/OPTION-STRATEGY-BUILDER-ARCHITECT-PRD.md` §6: the execution gate
accepts **long CE / long PE only**, from *any* source — builder, API, imported
config, or a hand-built `TradeIntent`. The playbook and engine layers
intentionally support wider structures (`bull_call_spread`, `strangle`, …); that
breadth is not a defense, so the check lives at the broker boundary rather than
in the authoring UI.

Three properties are enforced, each with its own rejection reason so a soak can
count them:

* **structure type** — must be in the allowed set;
* **leg count** — exactly one leg (no spreads, no straddles, no multi-leg);
* **leg side** — must be ``BUY`` (a short option has unbounded loss and needs
  margin, which V1 never models).

The option type suffix (``CE``/``PE``) is checked when the symbol carries one,
so a payload labelled ``long_call`` with a put inside it is rejected too.
"""

from __future__ import annotations

import logging
from typing import Any, Iterable

logger = logging.getLogger(__name__)

#: What V1 may open: a long call or a long put, nothing else.
V1_ALLOWED_STRUCTURES: frozenset[str] = frozenset({"long_call", "long_put"})

#: The wider profile — research and the frozen options-backtest path only.
#: Never the default on a forward runner; a caller must ask for it by name.
RESEARCH_STRUCTURES: frozenset[str] = frozenset(
    {
        "long_call",
        "long_put",
        "bull_call_spread",
        "bear_put_spread",
        "straddle",
        "long_straddle",
        "short_straddle",
        "strangle",
        # Single-expiry multi-leg (2-4 legs) served by MultiLegStructure.
        # Defined risk by construction (bought wings), so the whitelist is the
        # only check these need — leg count and side are the strategy's plan.
        "iron_fly",
        "iron_condor",
        "broken_wing_butterfly",
        "multi_leg",
        "calendar_spread",
    }
)

#: structure type → the option side its single leg must be.
_EXPECTED_SIDE = {"long_call": "CE", "long_put": "PE"}

#: Rejection reasons — stable identifiers, safe to log and count.
REASON_STRUCTURE_TYPE = "STRUCTURE_NOT_IN_V1"
#: Phase 1 (Plan v2.1 §6.1): the consolidated Pre-Trade Risk Gate reasons.
#: These are the ONLY runtime permission vocabulary — UI/bridge/API no
#: longer invent their own refusals, clamps, or fallbacks.
REASON_STRUCTURE_NOT_PERMITTED = "STRUCTURE_NOT_PERMITTED"
REASON_MAX_LOSS_EXCEEDED = "MAX_LOSS_EXCEEDED"
REASON_QUANTITY_CEILING = "QUANTITY_ABOVE_CEILING"
REASON_ORDER_VALUE_EXCEEDED = "ORDER_VALUE_EXCEEDED"
REASON_KILL_SWITCH = "KILL_SWITCH_ENGAGED"
REASON_LEG_COUNT = "MULTI_LEG_NOT_IN_V1"
REASON_LEG_SIDE = "SHORT_OPTION_NOT_IN_V1"
REASON_OPTION_SIDE = "OPTION_SIDE_MISMATCH"
#: Contract validity at the decision (§4.2: halt with an explicit reason, never
#: substitute a contract, a lot size, or a quote the market is not offering).
REASON_NO_EXPIRY = "NO_EXPIRY_ON_CALENDAR"
REASON_EXPIRY_TOO_NEAR = "EXPIRY_BELOW_MIN_DAYS"
REASON_NO_CONTRACT = "NO_CHAIN_CONTRACT"
REASON_NO_STRIKE = "NO_STRIKE_IN_TOLERANCE"
REASON_NO_LOT_SIZE = "NO_CHAIN_LOT_SIZE"
REASON_NO_FRESH_QUOTE = "NO_FRESH_QUOTE"


class StructureNotAllowedError(ValueError):
    """An intent the execution gate refuses. Carries its rejection ``reason``."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


class ContractValidityError(ValueError):
    """The contract the entry would trade is not a valid one — refuse it.

    Same shape as :class:`StructureNotAllowedError` so a soak counts rejection
    classes off ``reason`` rather than off log text.
    """

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


def _option_side(symbol: str) -> str | None:
    """``"CE"``/``"PE"`` when the symbol is suffixed like an index option."""
    upper = str(symbol or "").upper()
    if upper.endswith("CE"):
        return "CE"
    if upper.endswith("PE"):
        return "PE"
    return None


def check_intent(intent: object, allowed: Iterable[str] = V1_ALLOWED_STRUCTURES) -> None:
    """Raise :class:`StructureNotAllowedError` unless ``intent`` passes the gate.

    Fail-closed: an intent that is not a ``TradeIntent`` with a ``legs``
    sequence is rejected rather than let through.
    """
    allowed_set = set(allowed)
    structure_type = str(getattr(intent, "structure_type", "") or "")

    if structure_type not in allowed_set:
        raise StructureNotAllowedError(
            REASON_STRUCTURE_TYPE,
            f"structure_type {structure_type!r} is not executable here "
            f"(allowed: {sorted(allowed_set)})",
        )

    legs = getattr(intent, "legs", None)
    if legs is None:
        raise StructureNotAllowedError(
            REASON_LEG_COUNT, f"{structure_type}: intent exposes no legs to check"
        )
    legs = tuple(legs)

    # The one-leg / BUY / option-side rules are properties of the V1 structures
    # themselves (a long call is one bought contract). A wider profile is a
    # research book: it may hold short legs by construction, so only the
    # whitelist above applies there.
    if not allowed_set <= V1_ALLOWED_STRUCTURES:
        return

    if len(legs) != 1:
        raise StructureNotAllowedError(
            REASON_LEG_COUNT,
            f"{structure_type}: V1 executes one leg, got {len(legs)}",
        )

    leg = legs[0]
    side = str(getattr(leg, "side", "") or "").upper()
    if side != "BUY":
        raise StructureNotAllowedError(
            REASON_LEG_SIDE,
            f"{structure_type}: leg side is {side!r}; V1 buys premium only "
            f"(a short option has unbounded loss)",
        )

    expected = _EXPECTED_SIDE.get(structure_type)
    actual = _option_side(getattr(leg, "trading_symbol", ""))
    if expected is not None and actual is not None and actual != expected:
        raise StructureNotAllowedError(
            REASON_OPTION_SIDE,
            f"{structure_type} requires a {expected} contract, "
            f"leg carries {actual} ({leg.trading_symbol})",
        )


def check_structure_type(
    structure_type: str, allowed: Iterable[str] = V1_ALLOWED_STRUCTURES
) -> None:
    """Gate the bridge's own choice before it builds contracts for it."""
    allowed_set = set(allowed)
    if structure_type not in allowed_set:
        raise StructureNotAllowedError(
            REASON_STRUCTURE_TYPE,
            f"structure_type {structure_type!r} is not executable here "
            f"(allowed: {sorted(allowed_set)})",
        )


# --------------------------------------------------------------------------- #
# Pre-Trade Risk Gate (Phase 1, Plan v2.1 §6.1) — the ONE runtime gate
# --------------------------------------------------------------------------- #


class PreTradeRiskGate:
    """Permission for a specific opening trade, decided outside the strategy.

    The strategy owns *intent* (what it wants); this gate owns *permission*
    (whether this account/mode may do it, at this size, right now). Its
    rulebook is Layer-1 policy (``config/risk_limits.yaml``, Phase 0):
    loaded fail-closed by :func:`backtest.risk_limits.load_risk_limits`,
    so constructing a gate over a broken rulebook raises rather than
    permitting. Legacy module-level ``check_*`` functions above remain the
    broker-boundary leg checks and are unchanged.
    """

    def __init__(
        self,
        limits: Any = None,
        *,
        mode: str = "paper",
        budget: Any = None,
        book: Any = None,
    ) -> None:
        if limits is None:
            from backtest.risk_limits import load_risk_limits

            limits = load_risk_limits()  # fail-closed: raises on a bad rulebook
        self.limits = limits
        self.mode = str(mode or "paper").strip().lower()
        self.kill_switch_engaged = bool(
            getattr(limits, "kill_switch_engaged_on_boot", False)
        )
        #: The cumulative budget (ADR-01 step 5). It needs the open book; a gate
        #: with no book attached still answers every per-trade question and
        #: simply skips the aggregate one, which is why wiring is additive.
        self._budget = budget
        self._explicit_budget = budget is not None
        self._open_structures: Any = None
        #: The last budget verdict, for the UI/journal to show *why*.
        self.last_reservation: Any = None
        if book is not None:
            self.attach_book(book)

    # -- the book -----------------------------------------------------------

    def attach_book(self, book: Any) -> "PreTradeRiskGate":
        """Let this gate see the open book, so it can judge the aggregate.

        ``book`` is any object exposing ``get_open_structures()`` — the paper
        broker, the live broker, or a test double. The budget is rebuilt over
        it so a re-attached book can never leave stale room behind.
        """
        getter = getattr(book, "get_open_structures", None)
        if not callable(getter):
            raise TypeError(
                f"{type(book).__name__} exposes no get_open_structures(); "
                "the risk gate cannot judge the aggregate without it"
            )
        self._open_structures = getter
        if not self._explicit_budget:
            self._budget = None
        return self

    def _budget_for_checks(self) -> Any:
        """The budget, or ``None`` when no book was ever attached."""
        if self._budget is not None:
            return self._budget
        if self._open_structures is None:
            return None
        from backtest.options.risk_budget import RiskBudget

        self._budget = RiskBudget(self.limits, book=self._open_structures)
        return self._budget

    def budget_summary(self) -> dict[str, Any] | None:
        """Pools used/remaining for the UI; ``None`` when no book is attached."""
        budget = self._budget_for_checks()
        return None if budget is None else budget.summarise()

    # -- the cumulative check ----------------------------------------------

    def _check_budget(self, risk: Any, *, fallback_reserve_inr: float | None = None) -> Any:
        """Judge one opening against everything already open.

        Returns the :class:`Reservation` (``None`` when no book is attached) so
        the caller can show the numbers. A refusal that the budget says is
        *enforcing* raises :class:`StructureNotAllowedError` with the budget's
        own reason code; a shadow refusal is logged and allowed, because that
        is the whole point of shadow mode.
        """
        budget = self._budget_for_checks()
        if budget is None:
            return None
        reservation = budget.check_opening(
            structure_type=risk.structure_type,
            underlying=risk.underlying,
            expiry=risk.expiry,
            declared_max_loss_inr=risk.declared_max_loss_inr,
            is_defined_risk=risk.is_defined_risk,
            fallback_reserve_inr=fallback_reserve_inr,
        )
        self.last_reservation = reservation
        if reservation.blocked:
            reason = (reservation.reasons or ("RISK_BUDGET_REFUSED",))[0]
            raise StructureNotAllowedError(
                reason,
                " ".join(reservation.notes) or "the risk budget refused this opening",
            )
        if reservation.refused:
            logger.warning(
                "[risk-budget] SHADOW would refuse %s %s/%s: %s",
                risk.structure_type,
                risk.underlying,
                risk.expiry,
                " ".join(reservation.notes),
            )
        return reservation

    def check_intent(self, intent: Any, *, fallback_reserve_inr: float | None = None) -> Any:
        """Convenience for a caller holding only an intent (no quotes yet).

        Delegates to :meth:`check_opening`, so intent-shaped and
        number-shaped callers run the *same* code and the *same* budget. That
        is what makes the engine and the dashboard verdicts one answer rather
        than two rulebooks that happen to agree (ADR-01 step 5, merge gate:
        UI/engine verdict parity).
        """
        from backtest.options.risk_budget import open_risk_from_intent

        risk = open_risk_from_intent(intent)
        return self.check_opening(
            risk.structure_type,
            underlying=risk.underlying,
            expiry=risk.expiry,
            declared_max_loss_inr=risk.declared_max_loss_inr,
            is_defined_risk=risk.is_defined_risk,
            fallback_reserve_inr=fallback_reserve_inr,
        )

    def permitted_structures(self) -> frozenset[str]:
        """Structures this mode may trade at all (entitlement, §7 layer 2)."""
        return self.limits.permitted_structures(self.mode)

    def check_opening(
        self,
        structure_type: str,
        *,
        quantity: int = 1,
        worst_case_loss_inr: float | None = None,
        order_value_inr: float | None = None,
        underlying: str = "",
        expiry: Any = None,
        declared_max_loss_inr: float | None = None,
        is_defined_risk: bool = True,
        fallback_reserve_inr: float | None = None,
    ) -> Any:
        """Raise :class:`StructureNotAllowedError` unless this opening is permitted.

        ``worst_case_loss_inr``/``order_value_inr`` are checked when the
        caller can state them (an intent that can state neither is refused
        by contract validation upstream, plan §4.3 — the gate never has to
        guess a number here).
        """
        if self.kill_switch_engaged:
            raise StructureNotAllowedError(
                REASON_KILL_SWITCH, "kill switch is engaged; no openings permitted"
            )
        structure = str(structure_type or "").strip().lower()
        if structure not in self.permitted_structures():
            raise StructureNotAllowedError(
                REASON_STRUCTURE_NOT_PERMITTED,
                f"structure {structure!r} is not entitled for mode {self.mode!r} "
                f"(permitted: {sorted(self.permitted_structures())})",
            )
        if int(quantity) < 1 or int(quantity) > int(self.limits.per_runner_max_lots):
            raise StructureNotAllowedError(
                REASON_QUANTITY_CEILING,
                f"quantity {quantity} outside [1, {self.limits.per_runner_max_lots}] "
                "(Layer-1 per-runner ceiling — refused, not clamped)",
            )
        if (
            worst_case_loss_inr is not None
            and float(worst_case_loss_inr) > float(self.limits.per_trade_max_loss_inr)
        ):
            raise StructureNotAllowedError(
                REASON_MAX_LOSS_EXCEEDED,
                f"worst-case loss ₹{float(worst_case_loss_inr):,.0f} exceeds the "
                f"per-trade ceiling ₹{float(self.limits.per_trade_max_loss_inr):,.0f}",
            )
        if (
            order_value_inr is not None
            and float(order_value_inr) > float(self.limits.per_runner_max_order_value_inr)
        ):
            raise StructureNotAllowedError(
                REASON_ORDER_VALUE_EXCEEDED,
                f"order value ₹{float(order_value_inr):,.0f} exceeds the per-runner "
                f"ceiling ₹{float(self.limits.per_runner_max_order_value_inr):,.0f}",
            )

        # ADR-01 step 5 — the aggregate. Judged last, on the same rulebook, so
        # the per-trade ceiling keeps its own reason code and a soak can still
        # tell "too big alone" from "too big with everything else".
        #
        # Only when the caller actually states a risk context. A bare
        # ``check_opening(structure, quantity=…, worst_case_loss_inr=…)`` is
        # the pre-intent question the bridge asks before a ``TradeIntent``
        # exists; it has no declared risk to charge and no expiry to
        # concentrate in. Refusing it for a number the caller could not have
        # supplied would block every entry, and skipping it silently is why
        # the intent-level call below carries the full context.
        if not (underlying or expiry is not None or declared_max_loss_inr is not None):
            return None

        from backtest.options.risk_budget import OpenRisk

        return self._check_budget(
            OpenRisk(
                structure_type=structure,
                underlying=str(underlying or "").upper(),
                expiry=expiry,
                declared_max_loss_inr=declared_max_loss_inr,
                is_defined_risk=bool(is_defined_risk),
            ),
            fallback_reserve_inr=fallback_reserve_inr,
        )
