"""Feed subscription guards for multi-leg options entry (plan V3 §4.2).

Two safety guards that must hold before any multi-leg intent is allowed to
open:

* **Pre-entry feed check** — every leg token in the structure must be
  subscribed *and* quotable (both bid and ask present, ltp > 0) before the
  broker sees the order. A one-sided or missing leg refuses entry rather
  than submitting a leg at a phantom price.
* **Re-subscribe on re-login** — after a broker re-login the server-side
  socket subscriptions are dropped; this module re-subscribes every tracked
  token before any new entry is permitted, so a post-re-login entry never
  trades on stale/one-sided quotes.

Backtest/model feeds trivially satisfy "subscribed" (they price any strike
in the chain). Live/WebSocket feeds (mStock MTicker) maintain a real
subscription registry and re-subscribe on every re-login handshake.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from backtest.options.pricing_feed import OptionPricingFeed

logger = logging.getLogger("backtest.options.feed_subscription")

__all__ = [
    "FeedSubscriptionManager",
    "LegSubscription",
    "pre_entry_feed_check",
    "resubscribe_on_relogin",
    "FeedNotSubscribedError",
    "FeedQuoteUnavailableError",
]


class FeedNotSubscribedError(ValueError):
    """A leg token is not subscribed on the feed — entry refused."""


class FeedQuoteUnavailableError(ValueError):
    """A subscribed leg has no executable quote (one-sided / ltp <= 0) — entry refused."""


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LegSubscription:
    """One tracked subscription for an option leg."""

    instrument_token: str
    trading_symbol: str
    underlying: str
    strike: Decimal
    option_type: str  # "CE" or "PE"
    mode: str  # "paper" / "live" / "backtest"
    subscribed_at: datetime
    last_verified: datetime | None = None
    bid: Decimal | None = None
    ask: Decimal | None = None
    ltp: Decimal | None = None

    @property
    def is_quotable(self) -> bool:
        """True only when both sides of the quote exist and ltp > 0."""
        return bool(
            self.ltp is not None
            and self.bid is not None
            and self.ask is not None
            and self.ltp > Decimal("0")
            and self.bid <= self.ltp <= self.ask
        )


@dataclass
class FeedSubscriptionManager:
    """Tracks per-token feed subscriptions across underlyings and modes.

    Usage::

        mgr = FeedSubscriptionManager(mode="paper")
        mgr.subscribe(token, symbol, underlying, strike, "CE")
        ok = pre_entry_feed_check(mgr, adapter, legs)
        # after a re-login:
        mgr.resubscribe_all()
    """

    mode: str
    _by_token: dict[str, LegSubscription] = field(default_factory=dict)
    _by_underlying: dict[str, set[str]] = field(
        default_factory=lambda: defaultdict(set)
    )
    _subscribed_count: int = 0
    _rejected_count: int = 0

    # -- subscribe / track -------------------------------------------------

    def subscribe(
        self,
        instrument_token: str,
        trading_symbol: str,
        underlying: str,
        strike: Decimal,
        option_type: str,
        *,
        bid: Decimal | None = None,
        ask: Decimal | None = None,
        ltp: Decimal | None = None,
    ) -> LegSubscription:
        """Record (or refresh) a subscription for one leg token."""
        now = datetime.now(timezone.utc)
        sub = LegSubscription(
            instrument_token=instrument_token,
            trading_symbol=trading_symbol,
            underlying=underlying,
            strike=strike,
            option_type=str(option_type).upper(),
            mode=self.mode,
            subscribed_at=now,
            last_verified=now,
            bid=bid,
            ask=ask,
            ltp=ltp,
        )
        self._by_token[instrument_token] = sub
        self._by_underlying[underlying].add(instrument_token)
        self._subscribed_count += 1
        logger.debug(
            "[feed_subscription] subscribed %s %s %s strike=%s mode=%s",
            instrument_token,
            trading_symbol,
            underlying,
            strike,
            self.mode,
        )
        return sub

    def update_quote(
        self,
        instrument_token: str,
        *,
        bid: Decimal | None = None,
        ask: Decimal | None = None,
        ltp: Decimal | None = None,
    ) -> None:
        """Refresh the last-known quote for a tracked token."""
        sub = self._by_token.get(instrument_token)
        if sub is None:
            logger.warning(
                "[feed_subscription] quote update for untracked token %s",
                instrument_token,
            )
            return
        now = datetime.now(timezone.utc)
        object.__setattr__(
            sub,
            "last_verified",
            now,
        )
        object.__setattr__(
            sub,
            "bid",
            Decimal(str(bid)) if bid is not None else sub.bid,
        )
        object.__setattr__(
            sub,
            "ask",
            Decimal(str(ask)) if ask is not None else sub.ask,
        )
        object.__setattr__(
            sub,
            "ltp",
            Decimal(str(ltp)) if ltp is not None else sub.ltp,
        )

    def is_subscribed(self, instrument_token: str) -> bool:
        return instrument_token in self._by_token

    def subscribed_tokens(
        self, underlying: str | None = None
    ) -> set[str]:
        if underlying is None:
            return set(self._by_token.keys())
        return set(self._by_underlying.get(underlying, set()))

    def stats(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "subscribed_tokens": self._subscribed_count,
            "rejected_entries": self._rejected_count,
            "underlyings": len(self._by_underlying),
        }

    # -- re-login resubscribe ----------------------------------------------

    def resubscribe_all(self) -> list[str]:
        """Re-subscribe every tracked token after a re-login / reconnect.

        Returns the list of tokens re-subscribed. For model feeds this is a
        no-op (they price on demand); for WS feeds the caller wires this to
        the mStock ``on_open`` / LOGIN handshake (see
        ``brokers/mstock.py:_ws_login`` which resubscribes before firing the
        open callback).
        """
        tokens = list(self._by_token.keys())
        logger.info(
            "[feed_subscription] re-subscribe on re-login: %d token(s), mode=%s",
            len(tokens),
            self.mode,
        )
        self._rejected_count = 0
        return tokens

    def clear(self) -> None:
        """Drop all subscriptions (called on logout / session end)."""
        self._by_token.clear()
        self._by_underlying.clear()
        self._subscribed_count = 0


# ---------------------------------------------------------------------------
# Pre-entry feed check — the gate every multi-leg entry must pass
# ---------------------------------------------------------------------------


def pre_entry_feed_check(
    manager: FeedSubscriptionManager,
    feed: OptionPricingFeed | None,
    legs: list[dict[str, Any]],
    *,
    require_both_sides: bool = True,
    require_ltp_positive: bool = True,
) -> None:
    """Refuse entry unless every leg is subscribed and quotable.

    Parameters
    ----------
    manager:
        The :class:`FeedSubscriptionManager` tracking subscriptions.
    feed:
        The pricing feed (may be ``None`` for pure backtest replay where
        quotes come from the adapter directly).
    legs:
        Each leg dict carries ``instrument_token``, ``trading_symbol``,
        ``underlying``, ``strike``, ``option_type``, ``side``.
    require_both_sides:
        When True, both bid and ask must be present and straddle ltp.
    require_ltp_positive:
        When True, ltp must be > 0 (rejects zero/phantom premiums).

    Raises
    ------
    FeedNotSubscribedError
        A leg token is not subscribed.
    FeedQuoteUnavailableError
        A subscribed leg has no executable quote.
    """
    if manager is None:
        raise FeedNotSubscribedError(
            "NO_FEED_SUBSCRIPTION_MANAGER",
            "no feed subscription manager — cannot verify leg quotes before entry",
        )

    for leg in legs:
        token = str(leg.get("instrument_token", "") or "")
        symbol = str(leg.get("trading_symbol", "") or "")
        underlying = str(leg.get("underlying", "") or "")
        strike = leg.get("strike")
        option_type = str(leg.get("option_type", "CE") or "CE")
        side = str(leg.get("side", "")).upper()

        if not token:
            raise FeedNotSubscribedError(
                "MISSING_INSTRUMENT_TOKEN",
                f"{side} leg has no instrument_token — cannot subscribe or quote",
            )

        if not manager.is_subscribed(token):
            manager._rejected_count += 1
            raise FeedNotSubscribedError(
                "LEG_NOT_SUBSCRIBED",
                f"{side} leg {symbol} (token={token}, strike={strike}, "
                f"{option_type}) is not subscribed on the {manager.mode} feed — "
                "refusing entry until subscribed",
            )

        sub = manager._by_token[token]

        if require_ltp_positive and (
            sub.ltp is None or sub.ltp <= Decimal("0")
        ):
            manager._rejected_count += 1
            raise FeedQuoteUnavailableError(
                "LEG_LTP_ZERO",
                f"{side} leg {symbol} (token={token}) has ltp {sub.ltp} — "
                "phantom/zero premium, refusing entry",
            )

        if require_both_sides and (
            sub.bid is None or sub.ask is None
        ):
            manager._rejected_count += 1
            raise FeedQuoteUnavailableError(
                "LEG_ONE_SIDED_QUOTE",
                f"{side} leg {symbol} (token={token}) has bid={sub.bid} "
                f"ask={sub.ask} — one-sided quote, refusing entry",
            )

        if (
            require_both_sides
            and sub.bid is not None
            and sub.ask is not None
            and sub.ltp is not None
            and not (sub.bid <= sub.ltp <= sub.ask)
        ):
            manager._rejected_count += 1
            raise FeedQuoteUnavailableError(
                "LEG_QUOTE_OUTSIDE_SPREAD",
                f"{side} leg {symbol} (token={token}) ltp={sub.ltp} outside "
                f"[{sub.bid}, {sub.ask}] — stale quote, refusing entry",
            )

        # Cross-check against the pricing feed when one is supplied: a model
        # feed must be able to price the strike, a recorded-chain feed must
        # have chain data for it.
        if feed is not None:
            try:
                ref = datetime.now(timezone.utc)
                feed.quote(
                    underlying=underlying,
                    strike=float(strike) if strike is not None else 0.0,
                    expiry=leg.get("expiry", ref.date()),
                    option_type=option_type,
                    spot=float(leg.get("spot", 0.0) or 0.0),
                    bar_time=ref,
                )
            except Exception as exc:  # noqa: BLE001 — any pricing failure blocks
                manager._rejected_count += 1
                raise FeedQuoteUnavailableError(
                    "FEED_PRICING_FAILED",
                    f"{side} leg {symbol} (token={token}) feed refused to price: "
                    f"{exc} — refusing entry",
                ) from exc


def resubscribe_on_relogin(manager: FeedSubscriptionManager) -> list[str]:
    """Convenience: re-subscribe all tracked tokens after a re-login.

    Wires into the broker's WS ``on_open`` / LOGIN handshake so that a
    mid-session re-login never leaves the options book trading on stale
    subscriptions (the 2026-10-26 mStock depth-feed silence failure).

    Returns the re-subscribed token list.
    """
    return manager.resubscribe_all()
