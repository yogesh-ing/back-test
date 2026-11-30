"""Generic broker contract layer (mStock Authentication UI epic + P3.x).

Defines the broker-agnostic contracts every broker implementation must
satisfy:

* :class:`BrokerAuthBase` — two-step auth (Task 1.1): mStock is the only
  implementation today; Zerodha / Upstox join later by subclassing it.
* :class:`BrokerOrderBase` — the order lifecycle (ticket P3.1): place /
  modify / cancel / book / margin. A live broker composes BOTH contracts
  (``class MStockBroker(BrokerAuthBase, BrokerOrderBase)``); an
  auth-only stub must not inherit the order contract.

Sessions established through the auth layer are consumed exclusively by
the Forward Testing engine and by order calls (P3.2+). Raw session
tokens never leave the backend.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "BrokerAuthBase",
    "BrokerOrderBase",
    "BrokerOrderId",
    "BrokerOrder",
    "BrokerPosition",
    "BrokerPositionUnavailable",
    "MarginInfo",
    "ORDER_STATUSES",
    "STATUS_UNAUTHENTICATED",
    "STATUS_AUTHENTICATED",
    "STATUS_EXPIRING_SOON",
    "STATUS_EXPIRED",
    "SESSION_STATUSES",
]


# ---------------------------------------------------------------------------
# Session status values (Session State Machine in
# instructions/Generic_Broker_Authentication.md)
# ---------------------------------------------------------------------------

STATUS_UNAUTHENTICATED = "unauthenticated"
STATUS_AUTHENTICATED = "authenticated"
STATUS_EXPIRING_SOON = "expiring_soon"
STATUS_EXPIRED = "expired"

#: Every value ``get_session_status()`` may report for ``status``.
SESSION_STATUSES = frozenset(
    {
        STATUS_UNAUTHENTICATED,
        STATUS_AUTHENTICATED,
        STATUS_EXPIRING_SOON,
        STATUS_EXPIRED,
    }
)


class BrokerAuthBase(ABC):
    """Abstract two-step broker authentication contract (Task 1.1).

    Every broker implementation must provide:

    * ``login(username, password)``  — step 1 (credentials)
    * ``verify_totp(totp_code)``     — step 2 (TOTP from authenticator app)
    * ``get_session_status()``       — status polling for the UI / engine guard
    * ``logout()``                   — clear all in-memory session state

    Security invariants for all implementations:

    * Credentials arrive at call time from the UI and are never stored,
      logged, or echoed in any response once the call completes.
    * The raw session token stays inside the backend (broker instance /
      session manager). It is never returned to the browser.
    * All session state is held in-memory only (lost on restart, by design
      for this epic).
    """

    broker_name: str = "unnamed"
    broker_display_name: str = "Unknown Broker"

    @abstractmethod
    def login(self, username: str, password: str) -> dict[str, Any]:
        """Step 1 auth — verify credentials.

        Parameters
        ----------
        username:
            User's broker account username (from the UI at runtime).
        password:
            User's broker account password. Used for this call only, then
            discarded — never stored on the instance.

        Returns
        -------
        dict
            ``{"success": bool, "message": str, "requires_totp": bool}``
            where ``requires_totp`` signals the UI to enable the TOTP field.
        """

    @abstractmethod
    def verify_totp(self, totp_code: str) -> dict[str, Any]:
        """Step 2 auth — finalize the session with a TOTP code.

        Must only succeed when preceded by a successful ``login()`` (the
        temp auth context from step 1 links the two calls).

        Returns
        -------
        dict
            ``{"success": bool, "message": str, "expires_at": str}``
            with ``expires_at`` an ISO-8601 timestamp (or empty string on
            failure). On success the implementation stores the session
            token + expiry in memory and clears the temp auth context.
        """

    @abstractmethod
    def get_session_status(self) -> dict[str, Any]:
        """Report the current session status for API polling / UI gating.

        Computed by comparing the current time against the in-memory
        ``expires_at``; implementations report ``expiring_soon`` when less
        than 30 minutes remain.

        Returns
        -------
        dict
            ``{"status": str, "expires_at": str | None, "broker": str}``
            where ``status`` is one of :data:`SESSION_STATUSES`
            (``unauthenticated | authenticated | expiring_soon | expired``)
            and ``broker`` is this broker's ``broker_name``.
        """

    @abstractmethod
    def logout(self) -> None:
        """Clear all in-memory session state (token, expiry, temp context)."""

    def is_authenticated(self) -> bool:
        """True while a valid session exists (``authenticated``/``expiring_soon``).

        Concrete default so gateways/routers can gate order calls on any
        broker implementation (fail-closed: any error reads as False).
        """
        try:
            return self.get_session_status().get("status") in (
                STATUS_AUTHENTICATED,
                STATUS_EXPIRING_SOON,
            )
        except Exception:  # noqa: BLE001 — an order gate must never crash open
            return False


# ---------------------------------------------------------------------------
# Order lifecycle values (ticket P3.1)
# ---------------------------------------------------------------------------

#: Every value a :class:`BrokerOrder` may report for ``status``.
ORDER_STATUSES = frozenset({"OPEN", "PARTIAL", "FILLED", "CANCELLED", "REJECTED", "EXPIRED"})


# ---------------------------------------------------------------------------
# Order contract value types (ticket P3.1)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BrokerOrderId:
    """A broker-issued order identifier (wraps the raw string id)."""

    value: str

    def __str__(self) -> str:  # ``f"/orders/{order_id}"`` stays URL-safe
        return self.value

    def __repr__(self) -> str:
        return f"BrokerOrderId({self.value!r})"


@dataclass
class BrokerOrder:
    """One order from the broker's point of view.

    Deliberately generic — the fields are the union the order lifecycle
    needs (place / modify / cancel / book / margin); broker-specific
    extensions (segment, product, disclosure) are optional.
    """

    broker_order_id: BrokerOrderId | None = None
    client_order_id: str | None = None
    symbol: str = ""
    side: str = "BUY"  # "BUY" | "SELL"
    quantity: int = 0
    order_type: str = "MARKET"  # "MARKET" | "LIMIT" | "STOP_LOSS" | ...
    limit_price: float | None = None
    status: str = "OPEN"
    filled_quantity: int = 0
    average_fill_price: float | None = None
    exchange: str | None = None
    product: str | None = None  # e.g. "INTRADAY" | "DELIVERY" | "MARGIN"
    created_at: str | None = None
    tag: dict = field(default_factory=dict)


@dataclass(frozen=True)
class BrokerPosition:
    """One netted position, as the venue reports it (ADR-03 §3).

    Deliberately a *broker* view, not ours: a position line is keyed by
    contract and signed quantity, with no knowledge of structures, legs or
    strategies. Reconciliation compares this against the internal book; it
    must never be built by asking the internal book what it holds.

    ``net_quantity`` is **signed** — positive long, negative short — because
    that is what makes a diff meaningful: a long 75 that the platform thinks is
    short 75 is a real disagreement, not two matching rows.
    """

    symbol: str
    net_quantity: int
    average_price: float | None = None
    product: str = ""
    exchange: str = ""
    segment: str = ""

    @property
    def is_long(self) -> bool:
        return self.net_quantity > 0

    @property
    def is_short(self) -> bool:
        return self.net_quantity < 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "net_quantity": self.net_quantity,
            "average_price": self.average_price,
            "product": self.product,
            "exchange": self.exchange,
            "segment": self.segment,
        }


class BrokerPositionUnavailable(RuntimeError):
    """The venue cannot report positions right now.

    A distinct exception on purpose (ADR-03 §2.1): "I could not ask" must never
    be confused with "I asked and there is nothing". The first is UNVERIFIED and
    keeps the book unproven; the second is evidence. Reconciliation treats this
    as a reason to withhold trust, never as an empty position list.
    """


@dataclass(frozen=True)
class MarginInfo:
    """Margin requirement for a prospective order (pre-trade check)."""

    initial_margin: float
    maintenance_margin: float
    available_margin: float | None = None
    is_funded: bool = True


# ---------------------------------------------------------------------------
# Order lifecycle contract (ticket P3.1)
# ---------------------------------------------------------------------------


class BrokerOrderBase(ABC):
    """Abstract order lifecycle contract — a broker that trades must provide all five.

    Composed with :class:`BrokerAuthBase` by live brokers; the order calls
    may only execute while an authenticated session is active (token from
    :meth:`BrokerAuthBase.verify_totp`) — an unauthenticated order call must
    fail cleanly, never half-send.

    * ``place_order(order)``              → the broker's order id
    * ``modify_order(order)``             → amend quantity/price/type
    * ``cancel_order(order)``             → cancel one open order
    * ``get_order_book()``                → every order the broker knows
    * ``calculate_order_margin(order)``   → pre-trade margin check
    * ``get_positions()``                 → netted positions (ADR-03; optional)

    ``get_positions()`` is the one surface a broker may legitimately lack, so it
    is **not** abstract: the default raises
    :class:`BrokerPositionUnavailable`, which reconciliation reports as
    UNVERIFIED. An auth-only or dry-run venue says so instead of pretending it
    holds nothing — an invented empty book would silently "reconcile" a real
    position out of existence.
    """

    broker_name: str = "unnamed"

    @abstractmethod
    def place_order(self, order: BrokerOrder) -> BrokerOrderId:
        """Place ``order`` with the broker and return the broker's order id.

        ``order.client_order_id`` is the idempotency key the broker should
        echo back (client-side dedupe); the returned
        :class:`BrokerOrderId` is what modify/cancel reference.
        """

    @abstractmethod
    def modify_order(self, order: BrokerOrder) -> None:
        """Amend the open order ``order.broker_order_id`` (qty/price/type).

        Raises on an unknown or already-settled id.
        """

    @abstractmethod
    def cancel_order(self, order: BrokerOrder) -> None:
        """Cancel the open order ``order.broker_order_id``.

        Raises on an unknown or already-settled id.
        """

    @abstractmethod
    def get_order_book(self) -> list[BrokerOrder]:
        """Every order the broker currently knows for this session."""

    def get_positions(self) -> list[BrokerPosition]:
        """Netted positions as the venue reports them (ADR-03 §2.1).

        The default is a refusal, not an empty list: a broker that cannot answer
        must be distinguishable from one that holds nothing.
        """
        raise BrokerPositionUnavailable(
            f"{getattr(self, 'broker_name', 'broker')} does not expose positions; "
            "reconciliation will report UNVERIFIED until it does"
        )

    @abstractmethod
    def calculate_order_margin(self, order: BrokerOrder) -> MarginInfo:
        """Margin the broker would require for ``order`` (without placing it)."""
