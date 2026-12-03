"""One option book per trading account (ADR-01 step 5, finding 2).

The cumulative risk budget is only as wide as the book it can see. A
``StrategyRunner`` holds exactly one structure at a time and constructs its own
``OptionPaperBroker``, so a budget attached to a single runner can only ever
count one structure — the aggregate would be arithmetically perfect and
practically blind.

An :class:`AccountBook` fans several brokers into one read-only book so the
budget sees what the *account* holds, not what one runner holds. No cash is
pooled, no runner trades through a shared object, and ``allocated_capital``
semantics are untouched.

**Deliberately strong references.** A weak book would drop a stopped runner's
open position the moment the runner is collected — the risk would stay real and
the gate would stop seeing it. An account book must never under-count, so the
trade-off is inverted: a runner that dies without deregistering keeps counting,
and the *only* thing that removes a broker is an explicit
:meth:`AccountBook.unregister` (or the process ending). Entries are keyed by
``runner_id``, so a restarted runner replaces its own entry rather than adding
one.

**What this does not fix:** two runners can still spend the same rupee, because
cash stays per-runner. Aggregating *risk* is this module's job; pooling
*capital* is a separate change with its own failure modes. Stated here so
nobody reads the shared book as a shared wallet.
"""

from __future__ import annotations

import threading
from typing import Any

#: One book per account label ("paper", "live").
_BOOKS: dict[str, "AccountBook"] = {}
_LOCK = threading.Lock()


class AccountBook:
    """Every open structure across the brokers of one account."""

    def __init__(self, account: str) -> None:
        self.account = str(account or "paper")
        #: runner_id (or broker identity) → (broker, label)
        self._entries: dict[str, tuple[Any, str]] = {}
        self._lock = threading.Lock()

    # -- membership -----------------------------------------------------

    def register(
        self, broker: Any, *, runner_id: str = "", label: str = ""
    ) -> "AccountBook":
        """Add a broker. Keyed by ``runner_id`` when given, so restarts replace."""
        if not callable(getattr(broker, "get_open_structures", None)):
            raise TypeError(
                f"{type(broker).__name__} exposes no get_open_structures(); "
                "it cannot hold structures in an account book"
            )
        key = str(runner_id or f"broker:{id(broker)}")
        with self._lock:
            self._entries[key] = (
                broker,
                str(label or runner_id or type(broker).__name__),
            )
        return self

    def unregister(
        self, broker: Any = None, *, runner_id: str = ""
    ) -> None:
        """Remove entries — ``runner_id``, and any entry holding ``broker``.

        Both forms are used together on stop: the runner-keyed entry (replaced
        on restart) and the broker-keyed entry the bridge made so the book could
        never be blind.
        """
        with self._lock:
            if runner_id:
                self._entries.pop(str(runner_id), None)
            if broker is not None:
                for key, (held, _) in list(self._entries.items()):
                    if held is broker:
                        self._entries.pop(key, None)

    def brokers(self) -> list[Any]:
        """The distinct brokers, one entry per identity."""
        seen: set[int] = set()
        alive: list[Any] = []
        with self._lock:
            for broker, _ in self._entries.values():
                if id(broker) in seen:
                    continue
                seen.add(id(broker))
                alive.append(broker)
        return alive

    def labels(self) -> list[str]:
        with self._lock:
            return sorted(label for _, label in self._entries.values())

    # -- the read the budget makes --------------------------------------

    def get_open_structures(self) -> list[Any]:
        """Fan-in of every broker's open structures.

        Deduplicated by **broker identity only** — never by ``structure_id``.
        Broker-minted ids are not globally unique (two brokers starting in the
        same second both mint ``struct_<ts>_0001``), and de-duplicating on them
        silently merged four structures into one: the aggregate under-counted
        open risk, which is the one error this class must not make. The same
        object appearing in two brokers therefore counts twice — an over-count,
        which blocks a trade rather than permitting one.
        """
        structures: list[Any] = []
        for broker in self.brokers():
            structures.extend(broker.get_open_structures())
        return structures

    def snapshot(self) -> dict[str, Any]:
        return {
            "account": self.account,
            "brokers": len(self.brokers()),
            "labels": self.labels(),
            "open_structures": len(self.get_open_structures()),
        }

    def __len__(self) -> int:
        return len(self.get_open_structures())


def get_account_book(account: str) -> AccountBook:
    """The process-wide book for ``account`` ("paper" / "live")."""
    label = str(account or "paper")
    with _LOCK:
        book = _BOOKS.get(label)
        if book is None:
            book = AccountBook(label)
            _BOOKS[label] = book
        return book


def reset_account_books() -> None:
    """Drop every registry entry — tests only; a process never needs this."""
    with _LOCK:
        _BOOKS.clear()
