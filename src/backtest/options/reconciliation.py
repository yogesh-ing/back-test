"""Diff the platform's book against the venue's (ADR-03 §2.1).

The classifier is **pure**: it takes the venue's positions and our own belief
and returns a report. No repair, no adoption, no auto-close — the ADR is
explicit that a mismatch is reported to a human, because automatic fixes on a
mismatch are how a small bug becomes a large loss.

Three statuses, and the third exists so that silence can never look like
agreement:

* ``matched``     — every contract agrees on signed quantity;
* ``discrepancy`` — at least one contract is missing, unknown, or different;
* ``unverified``  — we could not ask. **Never** treated as ``matched``: an
  unreachable venue is the most likely cause of a missing position, so reading
  "no answer" as "no problem" inverts the evidence.

Why signed quantities: a long 75 that the platform believes is short 75 is a
real disagreement. Comparing magnitudes only would silently bless it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

#: Report statuses.
STATUS_MATCHED = "matched"
STATUS_DISCREPANCY = "discrepancy"
STATUS_UNVERIFIED = "unverified"

#: Why a reconciliation ran (ADR-03 §2.4).
SOURCE_BOOT = "boot"
SOURCE_RECONNECT = "reconnect"
SOURCE_TIMER = "timer"
SOURCE_ORDER = "order"

#: Discrepancy kinds — stable strings; they land in alerts and (next slice) the
#: quarantine table.
MISSING_AT_BROKER = "MISSING_AT_BROKER"
UNKNOWN_AT_BROKER = "UNKNOWN_AT_BROKER"
QUANTITY_MISMATCH = "QUANTITY_MISMATCH"


@dataclass(frozen=True)
class InternalLeg:
    """What the platform believes it holds, per contract, signed."""

    symbol: str
    net_quantity: int
    structure_id: str = ""

    @property
    def is_flat(self) -> bool:
        return self.net_quantity == 0


@dataclass(frozen=True)
class Discrepancy:
    """One contract the two books disagree about."""

    kind: str
    symbol: str
    internal_quantity: int | None = None
    broker_quantity: int | None = None
    structure_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "symbol": self.symbol,
            "internal_quantity": self.internal_quantity,
            "broker_quantity": self.broker_quantity,
            "structure_id": self.structure_id,
        }

    def describe(self) -> str:
        if self.kind == MISSING_AT_BROKER:
            return (
                f"{self.symbol}: platform holds {self.internal_quantity:+d}, "
                "venue reports nothing"
            )
        if self.kind == UNKNOWN_AT_BROKER:
            return (
                f"{self.symbol}: venue holds {self.broker_quantity:+d}, "
                "platform has no structure for it"
            )
        return (
            f"{self.symbol}: platform {self.internal_quantity:+d} vs "
            f"venue {self.broker_quantity:+d}"
        )


@dataclass(frozen=True)
class ReconcileReport:
    """The outcome of one reconciliation run."""

    status: str
    source: str
    matched: tuple[str, ...] = ()
    discrepancies: tuple[Discrepancy, ...] = ()
    unverified_reason: str | None = None
    ts_utc: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def ok(self) -> bool:
        """True only when both books were read and agreed."""
        return self.status == STATUS_MATCHED

    @property
    def verified(self) -> bool:
        """True when the venue answered at all (matched or discrepant)."""
        return self.status != STATUS_UNVERIFIED

    @property
    def has_discrepancies(self) -> bool:
        return bool(self.discrepancies)

    def by_kind(self, kind: str) -> tuple[Discrepancy, ...]:
        return tuple(d for d in self.discrepancies if d.kind == kind)

    @property
    def unknown_at_broker(self) -> tuple[Discrepancy, ...]:
        """Positions the venue holds that no structure explains — quarantine."""
        return self.by_kind(UNKNOWN_AT_BROKER)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "source": self.source,
            "ok": self.ok,
            "verified": self.verified,
            "matched": list(self.matched),
            "discrepancies": [d.to_dict() for d in self.discrepancies],
            "unverified_reason": self.unverified_reason,
            "ts_utc": self.ts_utc.isoformat(),
        }

    def summary(self) -> str:
        """One line for a log or an alert."""
        if self.status == STATUS_UNVERIFIED:
            return f"reconcile[{self.source}] UNVERIFIED: {self.unverified_reason}"
        if not self.discrepancies:
            return f"reconcile[{self.source}] matched ({len(self.matched)} contracts)"
        detail = "; ".join(d.describe() for d in self.discrepancies)
        return f"reconcile[{self.source}] {self.status}: {detail}"


# ---------------------------------------------------------------------------
# Our own view
# ---------------------------------------------------------------------------


def internal_legs_from_structures(structures: Iterable[Any]) -> list[InternalLeg]:
    """Net the platform's open legs into per-contract signed quantities.

    Duck-typed on purpose, like the rest of ADR-01/03: paper structures, live
    structures and test doubles all describe a leg slightly differently.
    """
    netted: dict[str, int] = {}
    owners: dict[str, str] = {}
    for structure in structures:
        structure_id = str(getattr(structure, "structure_id", "") or "")
        for leg in getattr(structure, "legs", ()) or ():
            status = str(getattr(leg, "status", "") or "").upper()
            if status and status not in ("OPEN", "POSITIONSTATUS.OPEN"):
                continue
            symbol = str(getattr(leg, "trading_symbol", "") or "")
            if not symbol:
                continue
            side = str(getattr(leg, "side", "") or "").upper()
            units = int(getattr(leg, "total_quantity", 0) or 0)
            signed = units if side == "BUY" else -units
            netted[symbol] = netted.get(symbol, 0) + signed
            owners.setdefault(symbol, structure_id)
    return [
        InternalLeg(
            symbol=symbol,
            net_quantity=quantity,
            structure_id=owners.get(symbol, ""),
        )
        for symbol, quantity in netted.items()
        if quantity != 0
    ]


# ---------------------------------------------------------------------------
# The classifier
# ---------------------------------------------------------------------------


def classify(
    broker_positions: Sequence[Any],
    internal_legs: Sequence[InternalLeg],
    *,
    source: str = SOURCE_TIMER,
    now: datetime | None = None,
) -> ReconcileReport:
    """Compare the two books. Pure: same inputs, same report."""
    broker_qty: dict[str, int] = {}
    for position in broker_positions:
        symbol = str(getattr(position, "symbol", "") or "")
        if not symbol:
            continue
        broker_qty[symbol] = broker_qty.get(symbol, 0) + int(
            getattr(position, "net_quantity", 0) or 0
        )
    internal_qty: dict[str, InternalLeg] = {
        leg.symbol: leg for leg in internal_legs if not leg.is_flat
    }

    matched: list[str] = []
    discrepancies: list[Discrepancy] = []

    for symbol, leg in internal_qty.items():
        venue = broker_qty.get(symbol)
        if venue is None:
            discrepancies.append(
                Discrepancy(
                    kind=MISSING_AT_BROKER,
                    symbol=symbol,
                    internal_quantity=leg.net_quantity,
                    structure_id=leg.structure_id,
                )
            )
        elif venue != leg.net_quantity:
            discrepancies.append(
                Discrepancy(
                    kind=QUANTITY_MISMATCH,
                    symbol=symbol,
                    internal_quantity=leg.net_quantity,
                    broker_quantity=venue,
                    structure_id=leg.structure_id,
                )
            )
        else:
            matched.append(symbol)

    for symbol, venue in broker_qty.items():
        if symbol in internal_qty or venue == 0:
            continue
        discrepancies.append(
            Discrepancy(kind=UNKNOWN_AT_BROKER, symbol=symbol, broker_quantity=venue)
        )

    return ReconcileReport(
        status=STATUS_DISCREPANCY if discrepancies else STATUS_MATCHED,
        source=source,
        matched=tuple(sorted(matched)),
        discrepancies=tuple(discrepancies),
        ts_utc=now or datetime.now(timezone.utc),
    )


def reconcile(
    broker: Any,
    internal_legs: Sequence[InternalLeg],
    *,
    source: str = SOURCE_TIMER,
    now: datetime | None = None,
) -> ReconcileReport:
    """Ask the venue, then classify.

    Every failure to *ask* — the typed refusal, a transport error, a venue that
    raises something unexpected — becomes ``unverified``. It never raises into a
    caller, because a reconciliation that can crash the trading loop is worse
    than no reconciliation: the book would be unverified *and* the runner dead.
    """
    try:
        positions = broker.get_positions()
    except Exception as exc:  # noqa: BLE001 — "could not ask" has one outcome
        return ReconcileReport(
            status=STATUS_UNVERIFIED,
            source=source,
            unverified_reason=f"{type(exc).__name__}: {exc}",
            ts_utc=now or datetime.now(timezone.utc),
        )
    return classify(positions, internal_legs, source=source, now=now)
