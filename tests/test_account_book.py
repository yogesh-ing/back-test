"""One book per account (ADR-01 step 5, finding 2).

A runner holds one structure and builds its own broker, so a per-runner budget
is blind by construction. These tests pin the fan-in: several brokers read as
one book, duplicates count once, and a discarded runner drops out without a
deregistration path to remember.
"""

from __future__ import annotations

import gc
from datetime import date

import pytest

from backtest.options.account_book import (
    AccountBook,
    get_account_book,
    reset_account_books,
)

EXPIRY = date(2026, 12, 3)


class _Structure:
    def __init__(self, structure_id: str, declared: float = 22_500.0):
        self.structure_id = structure_id
        self.structure_type = "iron_condor"
        self.underlying = "NIFTY"
        self.expiry = EXPIRY
        self.declared_max_loss_inr = declared
        self.is_defined_risk = True


class _Broker:
    def __init__(self, *structures):
        self.structures = list(structures)
        self.name = "broker"

    def get_open_structures(self):
        return list(self.structures)


@pytest.fixture(autouse=True)
def _clean_registry():
    reset_account_books()
    yield
    reset_account_books()


def test_one_book_reads_two_runners():
    book = AccountBook("paper")
    first, second = _Broker(_Structure("a")), _Broker(_Structure("b"))
    book.register(first, runner_id="r1", label="r1")
    book.register(second, runner_id="r2", label="r2")

    assert {s.structure_id for s in book.get_open_structures()} == {"a", "b"}
    assert len(book) == 2
    assert book.labels() == ["r1", "r2"]


def test_two_bridges_on_one_broker_count_once():
    book = AccountBook("paper")
    shared = _Broker(_Structure("a"))
    book.register(shared, runner_id="r1", label="r1")
    book.register(shared, runner_id="r2", label="r2")

    assert len(book.brokers()) == 1
    assert len(book.get_open_structures()) == 1


def test_a_forgotten_runner_keeps_counting():
    """Deliberate: dropping the last reference must NOT hide open risk.

    A collected broker whose structures are still open would be the gate
    under-counting, which is the one failure mode this class refuses to have.
    Only an explicit unregister removes a broker.
    """
    book = AccountBook("paper")
    keeper = _Broker(_Structure("keep"))
    book.register(keeper, runner_id="keeper")
    forgotten = _Broker(_Structure("open-risk"))
    book.register(forgotten, runner_id="forgotten")

    del forgotten
    gc.collect()

    assert {s.structure_id for s in book.get_open_structures()} == {"keep", "open-risk"}
    assert book.snapshot()["brokers"] == 2


def test_a_restarted_runner_replaces_its_own_entry():
    book = AccountBook("paper")
    book.register(_Broker(_Structure("old")), runner_id="r1")

    book.register(_Broker(_Structure("new")), runner_id="r1")

    assert [s.structure_id for s in book.get_open_structures()] == ["new"]
    assert book.snapshot()["brokers"] == 1


def test_explicit_unregister_works_too():
    book = AccountBook("paper")
    broker = _Broker(_Structure("a"))
    book.register(broker, runner_id="r1")

    book.unregister(broker)
    assert book.get_open_structures() == []

    book.register(broker, runner_id="r1")
    book.unregister(runner_id="r1")

    assert book.get_open_structures() == []


def test_a_broker_without_structures_is_refused():
    with pytest.raises(TypeError):
        AccountBook("paper").register(object())


def test_the_snapshot_is_readable():
    book = AccountBook("paper")
    broker = _Broker(_Structure("a"))
    book.register(broker, runner_id="r1", label="r1")

    assert book.snapshot() == {
        "account": "paper",
        "brokers": 1,
        "labels": ["r1"],
        "open_structures": 1,
    }


def test_the_registry_is_per_account():
    paper = get_account_book("paper")
    live = get_account_book("live")

    paper.register(_Broker(_Structure("p")), runner_id="r1")

    assert paper is get_account_book("paper"), "stable identity per account"
    assert len(paper) == 1
    assert len(live) == 0, "paper risk must never be judged against live room"


def test_reset_clears_every_account():
    get_account_book("paper").register(_Broker(_Structure("p")), runner_id="p1")
    get_account_book("live").register(_Broker(_Structure("l")), runner_id="l1")

    reset_account_books()

    assert len(get_account_book("paper")) == 0
    assert len(get_account_book("live")) == 0


def test_two_brokers_reporting_one_id_are_not_merged():
    """Broker-minted ids collide across brokers; merging on them hides risk.

    Two brokers that start in the same second both mint ``struct_<ts>_0001``.
    De-duplicating on ``structure_id`` collapsed four real structures into one
    and the budget under-counted. Identity of the broker is the only safe key:
    over-counting blocks a trade, under-counting permits one.
    """
    book = AccountBook("paper")
    book.register(_Broker(_Structure("struct_1")), runner_id="r1")
    book.register(_Broker(_Structure("struct_1")), runner_id="r2")

    assert len(book.get_open_structures()) == 2
