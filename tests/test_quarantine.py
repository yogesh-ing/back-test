"""Quarantine store (ADR-03 §2.3).

The properties that matter: an unknown position is *held aside*, survives a
restart, is not duplicated on every sweep, and is closed only by a named human.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from backtest.options.reconciliation import (
    MISSING_AT_BROKER,
    SOURCE_BOOT,
    SOURCE_TIMER,
    UNKNOWN_AT_BROKER,
    Discrepancy,
    ReconcileReport,
    STATUS_DISCREPANCY,
)
from backtest.options.quarantine import (
    STATE_OPEN,
    DbQuarantineStore,
    MemoryQuarantineStore,
)

NOW = datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc)
LATER = datetime(2026, 11, 28, 10, 5, tzinfo=timezone.utc)


def _report(*discrepancies, source=SOURCE_TIMER) -> ReconcileReport:
    return ReconcileReport(
        status=STATUS_DISCREPANCY,
        source=source,
        discrepancies=tuple(discrepancies),
        ts_utc=NOW,
    )


def _unknown(symbol: str, quantity: int) -> Discrepancy:
    return Discrepancy(kind=UNKNOWN_AT_BROKER, symbol=symbol, broker_quantity=quantity)


# ---------------------------------------------------------------------------
# Shared behaviour, proven on both stores
# ---------------------------------------------------------------------------


@pytest.fixture(params=["memory", "db"])
def store(request, tmp_path):
    """Both implementations, one contract."""
    if request.param == "memory":
        s = MemoryQuarantineStore()
        s.ensure_schema()
        return s

    from backtest.db.config import DatabaseConfig
    from backtest.db.manager import DatabaseManager

    config = DatabaseConfig(url=f"sqlite:///{tmp_path / 'quarantine.db'}")
    manager = DatabaseManager(config)
    manager.connect()
    s = DbQuarantineStore(manager)
    s.ensure_schema()
    return s


def test_an_unknown_position_is_quarantined(store):
    touched = store.record_report(
        _report(_unknown("ORPHAN", 75)), broker="paper", now=NOW
    )

    assert len(touched) == 1
    assert touched[0].symbol == "ORPHAN"
    assert touched[0].net_quantity == 75
    assert touched[0].state == STATE_OPEN
    assert [item.symbol for item in store.open_items()] == ["ORPHAN"]


def test_a_sweep_does_not_duplicate_the_episode(store):
    store.record_report(_report(_unknown("ORPHAN", 75)), broker="paper", now=NOW)
    store.record_report(_report(_unknown("ORPHAN", 75)), broker="paper", now=LATER)

    items = store.open_items()

    assert len(items) == 1
    assert items[0].last_seen_utc == LATER
    assert items[0].first_seen_utc == NOW, "first sighting never moves"


def test_a_quantity_change_is_recorded_not_silently_overwritten(store):
    store.record_report(_report(_unknown("ORPHAN", 75)), broker="paper", now=NOW)
    store.record_report(_report(_unknown("ORPHAN", -75)), broker="paper", now=LATER)

    item = store.open_items()[0]

    assert item.net_quantity == -75
    assert "75 -> -75" in item.note, "the change is evidence, not noise"


def test_only_unknown_positions_are_quarantined(store):
    """A missing leg is our error; there is nothing at the venue to hold aside."""
    missing = Discrepancy(
        kind=MISSING_AT_BROKER, symbol="GONE", internal_quantity=75, structure_id="s1"
    )

    touched = store.record_report(_report(missing), broker="paper", now=NOW)

    assert touched == []
    assert store.open_items() == []


def test_a_clean_report_touches_nothing(store):
    clean = ReconcileReport(status="matched", source=SOURCE_BOOT, ts_utc=NOW)

    assert store.record_report(clean, broker="paper", now=NOW) == []


def test_resolution_requires_a_named_human(store):
    item = store.record_report(_report(_unknown("ORPHAN", 75)), broker="paper", now=NOW)[0]

    with pytest.raises(ValueError):
        store.resolve(item.quarantine_id, by="  ", now=LATER)

    assert store.open_items(), "a refused resolution leaves the item open"


def test_resolution_closes_the_item_once(store):
    item = store.record_report(_report(_unknown("ORPHAN", 75)), broker="paper", now=NOW)[0]

    assert store.resolve(item.quarantine_id, by="ops", note="manual square-off", now=LATER)
    assert store.resolve(item.quarantine_id, by="ops", now=LATER) is False
    assert store.open_items() == []


def test_two_brokers_are_separate_episodes(store):
    store.record_report(_report(_unknown("ORPHAN", 75)), broker="paper", now=NOW)
    store.record_report(_report(_unknown("ORPHAN", 75)), broker="live", now=NOW)

    assert {item.broker for item in store.open_items()} == {"paper", "live"}


def test_items_serialise_for_an_alert(store):
    item = store.record_report(_report(_unknown("ORPHAN", 75)), broker="paper", now=NOW)[0]
    payload = item.to_dict()

    assert payload["symbol"] == "ORPHAN"
    assert payload["state"] == STATE_OPEN
    assert payload["first_seen_utc"].startswith("2026-11-28T10:00")


# ---------------------------------------------------------------------------
# The database store specifically: it must survive a restart
# ---------------------------------------------------------------------------


def test_db_timestamps_come_back_utc_aware(tmp_path):
    """SQLite returns naive datetimes; mixing them with aware ones is a bug."""
    from backtest.db.config import DatabaseConfig
    from backtest.db.manager import DatabaseManager

    manager = DatabaseManager(DatabaseConfig(url=f"sqlite:///{tmp_path / 'tz.db'}"))
    manager.connect()
    store = DbQuarantineStore(manager)
    store.ensure_schema()

    item = store.record_report(_report(_unknown("ORPHAN", 75)), broker="paper", now=NOW)[0]

    assert item.first_seen_utc.tzinfo is not None
    assert item.last_seen_utc.tzinfo is not None
    assert item.first_seen_utc == NOW
    assert store.open_items()[0].first_seen_utc == NOW, "and again on the read path"


def test_a_quarantine_survives_a_restart(tmp_path):
    from backtest.db.config import DatabaseConfig
    from backtest.db.manager import DatabaseManager

    url = f"sqlite:///{tmp_path / 'restart.db'}"

    def _store() -> DbQuarantineStore:
        manager = DatabaseManager(DatabaseConfig(url=url))
        manager.connect()
        store = DbQuarantineStore(manager)
        store.ensure_schema()
        return store

    first = _store()
    item = first.record_report(_report(_unknown("ORPHAN", 75)), broker="paper", now=NOW)[0]

    # A different process entirely — same file.
    second = _store()

    survivors = second.open_items()
    assert [s.symbol for s in survivors] == ["ORPHAN"]
    assert survivors[0].quarantine_id == item.quarantine_id
    assert second.resolve(item.quarantine_id, by="ops", now=LATER) is True
