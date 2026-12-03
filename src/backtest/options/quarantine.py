"""Quarantine for positions the venue holds and no structure explains (ADR-03 §2.3).

A quarantine that disappears on restart is not a quarantine, so the real store
is the database. An in-memory store exists for tests and for deployments with no
DB — the same interface, so callers never branch on which one they have.

Two rules this module enforces, both from the ADR:

* **Only ``UNKNOWN_AT_BROKER`` is quarantined.** A missing leg or a quantity
  mismatch is a discrepancy for a human to see, but it is *our* book that is
  wrong; there is nothing at the venue to hold aside.
* **Only a human resolves an item.** :meth:`QuarantineStore.resolve` requires a
  named resolver; nothing in the reconciler calls it. An automatically resolved
  quarantine is an automatically forgotten loss.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional, Sequence

from backtest.options.reconciliation import ReconcileReport

logger = logging.getLogger(__name__)

STATE_OPEN = "open"
STATE_RESOLVED = "resolved"


@dataclass
class QuarantineItem:
    """One quarantined contract."""

    quarantine_id: str
    broker: str
    symbol: str
    net_quantity: int
    source: str = "timer"
    first_seen_utc: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_seen_utc: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    state: str = STATE_OPEN
    resolved_by: Optional[str] = None
    resolved_at_utc: Optional[datetime] = None
    note: str = ""

    @property
    def is_open(self) -> bool:
        return self.state == STATE_OPEN

    def to_dict(self) -> dict[str, Any]:
        return {
            "quarantine_id": self.quarantine_id,
            "broker": self.broker,
            "symbol": self.symbol,
            "net_quantity": self.net_quantity,
            "source": self.source,
            "first_seen_utc": self.first_seen_utc.isoformat(),
            "last_seen_utc": self.last_seen_utc.isoformat(),
            "state": self.state,
            "resolved_by": self.resolved_by,
            "resolved_at_utc": (
                self.resolved_at_utc.isoformat() if self.resolved_at_utc else None
            ),
            "note": self.note,
        }


class QuarantineStore(ABC):
    """Where quarantined positions live."""

    @abstractmethod
    def ensure_schema(self) -> None:
        """Create the table if absent (idempotent)."""

    @abstractmethod
    def record_report(
        self, report: ReconcileReport, *, broker: str, now: datetime | None = None
    ) -> list[QuarantineItem]:
        """Quarantine every ``UNKNOWN_AT_BROKER`` in ``report``.

        Returns the items that were created or touched, so a caller can alert
        on *new* items without re-alerting on every sweep.
        """

    @abstractmethod
    def open_items(self) -> list[QuarantineItem]:
        """Every still-quarantined contract."""

    @abstractmethod
    def resolve(
        self, quarantine_id: str, *, by: str, note: str = "", now: datetime | None = None
    ) -> bool:
        """Close one item. Returns False when it was unknown or already resolved."""


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    """Read timestamps back as UTC-aware.

    SQLite returns ``DateTime(timezone=True)`` columns **naive**, so a row read
    from the database and one built in memory would differ in ``tzinfo`` and
    raise ``TypeError`` the first time anything compared them. Everything here is
    written in UTC; this makes that true on the way out as well.
    """
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _merge_note(previous: str, change: str) -> str:
    """Keep a compact trail of quantity changes on one episode row."""
    trail = f"{previous}; {change}" if previous else change
    return trail[-500:]


class MemoryQuarantineStore(QuarantineStore):
    """In-process store. Tests, and deployments with no database."""

    def __init__(self) -> None:
        self._items: dict[str, QuarantineItem] = {}

    def ensure_schema(self) -> None:
        return None

    def record_report(
        self, report: ReconcileReport, *, broker: str, now: datetime | None = None
    ) -> list[QuarantineItem]:
        stamp = now or datetime.now(timezone.utc)
        touched: list[QuarantineItem] = []
        for discrepancy in report.unknown_at_broker:
            existing = next(
                (
                    item
                    for item in self._items.values()
                    if item.broker == broker
                    and item.symbol == discrepancy.symbol
                    and item.is_open
                ),
                None,
            )
            quantity = int(discrepancy.broker_quantity or 0)
            if existing is None:
                import uuid

                item = QuarantineItem(
                    quarantine_id=f"q-{uuid.uuid4().hex[:12]}",
                    broker=broker,
                    symbol=discrepancy.symbol,
                    net_quantity=quantity,
                    source=report.source,
                    first_seen_utc=stamp,
                    last_seen_utc=stamp,
                )
                self._items[item.quarantine_id] = item
                touched.append(item)
                logger.warning(
                    "[quarantine] %s holds %s %+d with no structure (%s)",
                    broker,
                    item.symbol,
                    item.net_quantity,
                    report.source,
                )
                continue
            if existing.net_quantity != quantity:
                existing.note = _merge_note(
                    existing.note,
                    f"quantity {existing.net_quantity:+d} -> {quantity:+d} at "
                    f"{stamp.isoformat(timespec='seconds')}",
                )
                existing.net_quantity = quantity
            existing.last_seen_utc = stamp
            touched.append(existing)
        return touched

    def open_items(self) -> list[QuarantineItem]:
        return [item for item in self._items.values() if item.is_open]

    def resolve(
        self, quarantine_id: str, *, by: str, note: str = "", now: datetime | None = None
    ) -> bool:
        item = self._items.get(quarantine_id)
        if item is None or not item.is_open:
            return False
        if not str(by or "").strip():
            raise ValueError("quarantine must be resolved by a named operator")
        item.state = STATE_RESOLVED
        item.resolved_by = str(by)
        item.resolved_at_utc = now or datetime.now(timezone.utc)
        if note:
            item.note = _merge_note(item.note, f"resolved: {note}")
        logger.warning(
            "[quarantine] %s resolved by %s: %s",
            item.symbol,
            item.resolved_by,
            note or "-",
        )
        return True


class DbQuarantineStore(QuarantineStore):
    """Database-backed store over a :class:`DatabaseManager`."""

    def __init__(self, manager: Any) -> None:
        self.manager = manager

    def ensure_schema(self) -> None:
        from backtest.db.models import Base, OptionQuarantineRecord

        Base.metadata.create_all(
            self.manager.engine, tables=[OptionQuarantineRecord.__table__]
        )

    # -- internal ------------------------------------------------------

    def _row_to_item(self, row: Any) -> QuarantineItem:
        return QuarantineItem(
            quarantine_id=row.quarantine_id,
            broker=row.broker,
            symbol=row.symbol,
            net_quantity=int(row.net_quantity),
            source=row.source,
            first_seen_utc=_as_utc(row.first_seen_utc) or datetime.now(timezone.utc),
            last_seen_utc=_as_utc(row.last_seen_utc) or datetime.now(timezone.utc),
            state=row.state,
            resolved_by=row.resolved_by,
            resolved_at_utc=_as_utc(row.resolved_at_utc),
            note=row.note or "",
        )

    # -- interface ------------------------------------------------------

    def record_report(
        self, report: ReconcileReport, *, broker: str, now: datetime | None = None
    ) -> list[QuarantineItem]:
        from backtest.db.models import OptionQuarantineRecord

        stamp = now or datetime.now(timezone.utc)
        if not report.unknown_at_broker:
            return []
        touched: list[QuarantineItem] = []
        with self.manager.session() as session:
            for discrepancy in report.unknown_at_broker:
                quantity = int(discrepancy.broker_quantity or 0)
                row = (
                    session.query(OptionQuarantineRecord)
                    .filter(
                        OptionQuarantineRecord.broker == broker,
                        OptionQuarantineRecord.symbol == discrepancy.symbol,
                        OptionQuarantineRecord.state == STATE_OPEN,
                    )
                    .one_or_none()
                )
                if row is None:
                    import uuid
                    row = OptionQuarantineRecord(
                        quarantine_id="q-" + uuid.uuid4().hex[:12],
                        broker=broker,
                        symbol=discrepancy.symbol,
                        net_quantity=quantity,
                        source=report.source,
                        first_seen_utc=stamp,
                        last_seen_utc=stamp,
                        state=STATE_OPEN,
                    )
                    session.add(row)
                    logger.warning(
                        "[quarantine] %s holds %s %+d with no structure (%s)",
                        broker,
                        discrepancy.symbol,
                        quantity,
                        report.source,
                    )
                else:
                    if int(row.net_quantity) != quantity:
                        row.note = _merge_note(
                            row.note or "",
                            f"quantity {int(row.net_quantity):+d} -> {quantity:+d} at "
                            f"{stamp.isoformat(timespec='seconds')}",
                        )
                        row.net_quantity = quantity
                    row.last_seen_utc = stamp
                session.flush()
                touched.append(self._row_to_item(row))
        return touched

    def open_items(self) -> list[QuarantineItem]:
        from backtest.db.models import OptionQuarantineRecord

        with self.manager.session() as session:
            rows: Sequence[Any] = (
                session.query(OptionQuarantineRecord)
                .filter(OptionQuarantineRecord.state == STATE_OPEN)
                .order_by(OptionQuarantineRecord.first_seen_utc)
                .all()
            )
            return [self._row_to_item(row) for row in rows]

    def resolve(
        self, quarantine_id: str, *, by: str, note: str = "", now: datetime | None = None
    ) -> bool:
        from backtest.db.models import OptionQuarantineRecord

        if not str(by or "").strip():
            raise ValueError("quarantine must be resolved by a named operator")
        stamp = now or datetime.now(timezone.utc)
        with self.manager.session() as session:
            row = session.get(OptionQuarantineRecord, quarantine_id)
            if row is None or row.state != STATE_OPEN:
                return False
            row.state = STATE_RESOLVED
            row.resolved_by = str(by)
            row.resolved_at_utc = stamp
            if note:
                row.note = _merge_note(row.note or "", f"resolved: {note}")
            logger.warning("[quarantine] %s resolved by %s", row.symbol, by)
            return True
