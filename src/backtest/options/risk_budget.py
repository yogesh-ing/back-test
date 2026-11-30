"""Cumulative risk budget over the open book (ADR-01 step 3).

``per_trade_max_loss_inr`` judges one opening. This judges all of them
together: the sum of declared worst-case loss over the structures already open
plus the one being proposed, charged to two separate pools so a capped condor
and a naked strangle cannot consume each other's room.

Three properties matter more than the arithmetic:

**Derived, not accumulated.** The used amount is summed from the open book on
every check (``docs/adr/ADR-01-risk-budget.md`` §2.1). There is no counter to
desynchronise, so a structure that fails to close still counts, a restart
rebuilds the same number, and a bug can only mis-sum a list.

**The caller supplies any number this module cannot derive.** For a
defined-risk structure that is ``declared_max_loss_inr`` (recorded on the
structure, ADR-01 step 2). For an undefined-risk structure the platform has no
hedged/SPAN margin model, so ``fallback_reserve_inr`` is supplied by the caller
— and if it isn't, the structure is *counted* but not *priced*, which is said
out loud rather than guessed at.

**A refusal is a value, not an exception.** The budget returns a
:class:`Reservation`; the pre-trade gate (step 5) turns a refusal into the
``StructureNotAllowedError`` the caller already understands. That keeps the
arithmetic testable without a broker and keeps the error vocabulary in one
place.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

from backtest.risk_limits import PortfolioBudget, RiskLimits

#: Refusal reasons — stable strings; they land in journals, alerts and the UI.
REASON_POOL_EXHAUSTED = "RISK_POOL_EXHAUSTED"
REASON_EXPIRY_CONCENTRATION = "RISK_EXPIRY_CONCENTRATION"
REASON_UNATTRIBUTED = "RISK_UNATTRIBUTED"

#: Pool names as they appear in a decision (and in the summary).
POOL_DEFINED = "defined"
POOL_UNDEFINED = "undefined"


@dataclass(frozen=True)
class OpenRisk:
    """One open structure's contribution to the budget.

    ``declared_max_loss_inr`` is the **whole-structure** total, already
    including its lots (ADR-01 §2.3) — it is reserved as-is.
    """

    structure_type: str
    underlying: str
    expiry: Any = None
    declared_max_loss_inr: Optional[float] = None
    is_defined_risk: bool = True
    structure_id: str = ""

    @property
    def pool(self) -> str:
        return POOL_DEFINED if self.is_defined_risk else POOL_UNDEFINED

    @property
    def priced(self) -> bool:
        """True when this structure contributes rupees, not just a slot."""
        return self.declared_max_loss_inr is not None


def open_risk_from_structure(structure: Any) -> OpenRisk:
    """Adapt a booked structure (duck-typed) into an :class:`OpenRisk`.

    Deliberately duck-typed: the paper broker, the live broker and the
    persistence layer all describe a structure slightly differently, and a
    ``Protocol`` here would force each of them to import this module.
    """
    return OpenRisk(
        structure_type=str(getattr(structure, "structure_type", "") or ""),
        underlying=str(getattr(structure, "underlying", "") or "").upper(),
        expiry=getattr(structure, "expiry", None),
        declared_max_loss_inr=(
            float(structure.declared_max_loss_inr)
            if getattr(structure, "declared_max_loss_inr", None) is not None
            else None
        ),
        is_defined_risk=bool(getattr(structure, "is_defined_risk", True)),
        structure_id=str(getattr(structure, "structure_id", "") or ""),
    )


def open_risk_from_intent(intent: Any) -> OpenRisk:
    """Adapt a built ``TradeIntent`` into an :class:`OpenRisk`.

    This is the **one** shape the gate reads, whether the intent came from a
    strategy (engine path) or from the dashboard's manual entry (API path).
    That is what makes the two verdicts identical by construction rather than
    by two rulebooks happening to agree (ADR-01 step 5).
    """
    view = getattr(intent, "view", None)
    declared = getattr(intent, "declared_max_loss_inr", None)
    return OpenRisk(
        structure_type=str(getattr(intent, "structure_type", "") or ""),
        underlying=str(getattr(view, "underlying", "") or "").upper(),
        expiry=getattr(intent, "expiry", None),
        declared_max_loss_inr=(
            float(declared) if declared is not None else None
        ),
        is_defined_risk=bool(getattr(intent, "is_defined_risk", True)),
        structure_id="",
    )


@dataclass(frozen=True)
class Reservation:
    """The budget's verdict on one proposed opening."""

    allowed: bool
    mode: str
    pool: str
    reserved_inr: float = 0.0
    pool_limit_inr: float = 0.0
    pool_used_inr: float = 0.0
    reasons: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    observed: dict[str, Any] = field(default_factory=dict)

    @property
    def refused(self) -> bool:
        """True when a breach was *detected* (even if shadow mode allowed it)."""
        return bool(self.reasons)

    @property
    def blocked(self) -> bool:
        return not self.allowed

    @property
    def remaining_inr(self) -> float:
        return max(0.0, float(self.pool_limit_inr) - float(self.pool_used_inr))

    def __post_init__(self) -> None:
        # A bare ``("text")`` is a string, not a tuple — and a string in a
        # tuple-typed field silently turns ``as_dict()`` into a list of
        # characters. Normalise at construction rather than trusting callers.
        if isinstance(self.notes, str):
            object.__setattr__(self, "notes", (self.notes,))
        if isinstance(self.reasons, str):
            object.__setattr__(self, "reasons", (self.reasons,))

    def as_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "blocked": self.blocked,
            "refused": self.refused,
            "mode": self.mode,
            "pool": self.pool,
            "reserved_inr": self.reserved_inr,
            "pool_limit_inr": self.pool_limit_inr,
            "pool_used_inr": self.pool_used_inr,
            "remaining_inr": self.remaining_inr,
            "reasons": list(self.reasons),
            "notes": list(self.notes),
            "observed": dict(self.observed),
        }


class RiskBudget:
    """Sum open risk and decide whether one more opening fits.

    ``book`` yields the currently open structures (:class:`OpenRisk`). Pass a
    callable rather than a snapshot so every check reads the book as it is at
    that moment — that is what makes "derived, not accumulated" true.
    """

    def __init__(
        self,
        limits: RiskLimits | PortfolioBudget | None,
        *,
        book: Optional[Callable[[], Iterable[OpenRisk]]] = None,
    ) -> None:
        self.limits = limits
        budget = limits.portfolio if isinstance(limits, RiskLimits) else limits
        self.budget: Optional[PortfolioBudget] = budget
        self._book = book

    # -- construction helpers -------------------------------------------

    @classmethod
    def from_broker(cls, broker: Any, limits: Any) -> "RiskBudget":
        """Build a budget whose book is a broker's open structures."""

        def _book() -> list[OpenRisk]:
            getter = getattr(broker, "get_open_structures", None)
            if getter is None:
                return []
            return [open_risk_from_structure(s) for s in getter()]

        return cls(limits, book=_book)

    # -- the book -------------------------------------------------------

    def open_risk(self) -> list[OpenRisk]:
        """The book, adapted. Anything duck-typed is accepted.

        ``book`` may yield :class:`OpenRisk` or any object shaped like a
        booked structure (a paper ``StructurePosition``, a live one, a test
        double). Adapting here — rather than only in :meth:`from_broker` —
        means every caller gets the same tolerance, so a gate attached to a
        broker and a budget handed a plain list behave identically.
        """
        if self._book is None:
            return []
        return [
            item if isinstance(item, OpenRisk) else open_risk_from_structure(item)
            for item in self._book()
        ]

    def _used(self, open_risk: Iterable[OpenRisk]) -> tuple[float, float]:
        defined = 0.0
        undefined = 0.0
        for item in open_risk:
            if not item.priced:
                continue
            if item.is_defined_risk:
                defined += float(item.declared_max_loss_inr or 0.0)
            else:
                undefined += float(item.declared_max_loss_inr or 0.0)
        return defined, undefined

    # -- the check ------------------------------------------------------

    def check_opening(
        self,
        *,
        structure_type: str,
        underlying: str,
        expiry: Any,
        declared_max_loss_inr: float | None,
        is_defined_risk: bool = True,
        fallback_reserve_inr: float | None = None,
        quantity: int = 1,
    ) -> Reservation:
        """Decide whether one more opening fits the budget.

        ``declared_max_loss_inr`` is the whole-structure total. When a
        defined-risk structure declares none, that is refused rather than
        guessed (``RISK_UNATTRIBUTED``). For undefined-risk structures
        ``fallback_reserve_inr`` is the caller's price of the risk; without it
        the structure is counted but not priced, and the decision says so.
        """
        pool = POOL_DEFINED if is_defined_risk else POOL_UNDEFINED
        budget = self.budget
        if budget is None or not budget.enabled:
            return Reservation(
                allowed=True,
                mode=(budget.mode if budget is not None else "off"),
                pool=pool,
                notes=(
                    "no portfolio budget configured" if budget is None else "budget off",
                ),
                observed=self._observed(underlying, expiry, quantity),
            )

        open_risk = self.open_risk()
        defined_used, undefined_used = self._used(open_risk)
        pool_used = defined_used if is_defined_risk else undefined_used
        pool_limit = budget.pool_inr(is_defined_risk=is_defined_risk)

        reasons: list[str] = []
        notes: list[str] = []

        # 1. what this opening would reserve
        if is_defined_risk:
            if declared_max_loss_inr is None:
                reasons.append(REASON_UNATTRIBUTED)
                notes.append(
                    f"{structure_type}: defined-risk structure declares no "
                    "max_loss_inr — refusing rather than guessing a number"
                )
                reserve = 0.0
            else:
                reserve = float(declared_max_loss_inr)
        else:
            reserve = float(fallback_reserve_inr or 0.0)
            if not reserve:
                notes.append(
                    f"{structure_type}: undefined-risk opening has no reserve price "
                    "— counted against the per-expiry cap but not priced in the pool"
                )

        # 2. pool capacity
        if reserve and pool_used + reserve > pool_limit:
            reasons.append(REASON_POOL_EXHAUSTED)
            notes.append(
                f"{pool} pool: ₹{pool_used:,.0f} used + ₹{reserve:,.0f} requested "
                f"> ₹{pool_limit:,.0f} limit"
            )

        # 3. concentration in one expiry
        same_expiry = sum(
            1
            for item in open_risk
            if str(item.underlying).upper() == str(underlying).upper()
            and item.expiry == expiry
        )
        if same_expiry + 1 > int(budget.max_structures_per_expiry):
            reasons.append(REASON_EXPIRY_CONCENTRATION)
            notes.append(
                f"{underlying} {expiry}: {same_expiry} open + 1 requested "
                f"> {budget.max_structures_per_expiry} per expiry"
            )

        observed = {
            **self._observed(underlying, expiry, quantity),
            "defined_used_inr": defined_used,
            "undefined_used_inr": undefined_used,
            "same_expiry_open": same_expiry,
            "unpriced_open": sum(1 for item in open_risk if not item.priced),
        }

        if budget.mode == "shadow" and reasons:
            notes.append("shadow: would refuse " + ",".join(reasons))
            return Reservation(
                allowed=True,
                mode="shadow",
                pool=pool,
                reserved_inr=reserve,
                pool_limit_inr=pool_limit,
                pool_used_inr=pool_used,
                reasons=tuple(reasons),
                notes=tuple(notes),
                observed=observed,
            )

        return Reservation(
            allowed=not reasons,
            mode=budget.mode,
            pool=pool,
            reserved_inr=reserve,
            pool_limit_inr=pool_limit,
            pool_used_inr=pool_used,
            reasons=tuple(reasons),
            notes=tuple(notes),
            observed=observed,
        )

    @staticmethod
    def _observed(underlying: str, expiry: Any, quantity: int) -> dict[str, Any]:
        return {
            "underlying": str(underlying or "").upper(),
            "expiry": str(expiry) if expiry is not None else None,
            "quantity": int(quantity),
        }

    # -- reporting ------------------------------------------------------

    def summarise(self) -> dict[str, Any]:
        """Pools, remaining room and concentration — for the API and the UI.

        Reads the book on every call, so the numbers can never be stale
        relative to the structures they describe.
        """
        open_risk = self.open_risk()
        defined_used, undefined_used = self._used(open_risk)
        budget = self.budget
        per_expiry: dict[str, int] = {}
        for item in open_risk:
            key = f"{str(item.underlying).upper()}|{item.expiry}"
            per_expiry[key] = per_expiry.get(key, 0) + 1

        if budget is None:
            return {
                "configured": False,
                "mode": "off",
                "open_structures": len(open_risk),
                "defined_used_inr": defined_used,
                "undefined_used_inr": undefined_used,
                "per_expiry": per_expiry,
                "unattributed": [item.structure_id for item in open_risk if not item.priced],
            }

        defined_limit = budget.pool_inr(is_defined_risk=True)
        undefined_limit = budget.pool_inr(is_defined_risk=False)
        return {
            "configured": True,
            "mode": budget.mode,
            "enforcing": budget.enforcing,
            "open_structures": len(open_risk),
            "max_structures_per_expiry": budget.max_structures_per_expiry,
            "defined": {
                "used_inr": defined_used,
                "limit_inr": defined_limit,
                "remaining_inr": max(0.0, defined_limit - defined_used),
            },
            "undefined": {
                "used_inr": undefined_used,
                "limit_inr": undefined_limit,
                "remaining_inr": max(0.0, undefined_limit - undefined_used),
            },
            "per_expiry": per_expiry,
            "unattributed": [item.structure_id for item in open_risk if not item.priced],
        }
