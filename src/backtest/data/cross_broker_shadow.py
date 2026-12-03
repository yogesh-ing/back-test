"""Shadow-mode multi-venue depth feeds: peer brokers beside the primary ladder.

Built for the Upstox-primary migration (2026-12-02). The books trade on
Upstox's WebSocket ladder, and Dhan + mStock run as observe-only witnesses
that mirror the same contracts and record disagreements as ``shadow_diff``
rows for after-market reconciliation.

WHAT IT IS
----------
One shadow per (underlying, witness_venue) pair. Each shadow subscribes to
the same contracts the primary's hot ring holds, using the witness broker's
own WebSocket feed (``subscribe_tokens_ws`` / ``get_ws_quote``), and a slow
loop compares the two views and hands each comparison to the ``ENABLE_FEED``
recorder as a ``shadow_diff`` row.

Witness venues are configured via ``SHADOW_VENUES`` (comma-separated,
default ``dhan,mstock``). A venue that matches the primary is skipped (B5
symmetric rule: a primary never mirrors itself).

WHAT IT IS NOT
--------------
No gate of its own making, and not a price source: it has exactly one reader
in the trading path — :meth:`LiveChainProvider.peer_l1`, which the quote seam
asks before it believes a side of the book. That reader only ever gets the
peer's own L1 numbers back. Nothing here can write into the primary view,
subscribe a token on the primary, or spend an HTTP quote request. The gate
defaults to ``shadow`` and abstains whenever no witness has an answer, so a
second broker being logged out costs corroboration, never a trade.

Inert unless ``ENABLE_FEED`` is on; with no witness session it stays a parked
loop that opens its socket on the pass that first finds a token.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import date
from typing import Any, Optional

from backtest.data.feed_depth_recorder import _scalar, record_shadow_diff

logger = logging.getLogger("backtest.data.cross_broker_shadow")

#: Seconds between reconciliations of the subscription set and one diff sweep.
DEFAULT_INTERVAL_S = 10.0
#: Ceiling on contracts mirrored per underlying.
MAX_MIRRORED_KEYS = 120
#: Settle before the first diff sweep.
_FIRST_SWEEP_DELAY_S = 8.0
#: How often to re-ask the witness's instrument master while the terms index is empty.
_TERMS_RETRY_S = 300.0

#: Witness venues to mirror onto, comma-separated.  A venue matching the
#: primary is automatically skipped (no self-mirror).
SHADOW_VENUES_ENV = "SHADOW_VENUES"
DEFAULT_SHADOW_VENUES = "dhan,mstock"

#: underlying → {witness_venue → CrossBrokerShadow}
_ACTIVE: dict[str, dict[str, "CrossBrokerShadow"]] = {}
_ACTIVE_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Helpers (broker-agnostic)
# ---------------------------------------------------------------------------


def _venue(value: Any) -> str:
    """Normalise a venue/source name the way the policy keys read."""
    return str(value or "").strip().lower()


def _venue_of(chain_provider: Any) -> str:
    """The actual venue name of a chain provider."""
    broker = getattr(chain_provider, "broker", None)
    name = str(getattr(broker, "broker_name", "") or "").strip().lower()
    if name and name != "unnamed":
        return name
    from backtest.data.feed_depth_recorder import _broker_word

    return _broker_word(str(getattr(chain_provider, "source_name", "") or ""))


def mirrors_itself(primary_venue: str, witness_venue: str) -> bool:
    """B5 (symmetric): a primary never mirrors itself — in either direction."""
    primary, witness = _venue(primary_venue), _venue(witness_venue)
    return bool(primary) and primary == witness


def _terms_key(contract: Any) -> Optional[tuple[date, int, str]]:
    """``(expiry, strike, CE|PE)`` — the only identity two brokers agree on."""
    expiry = getattr(contract, "expiry", None)
    strike = getattr(contract, "strike", None)
    option_type = getattr(contract, "option_type", None)
    type_word = str(getattr(option_type, "value", option_type) or "").strip().upper()
    if expiry is None or strike is None or type_word not in ("CE", "PE"):
        return None
    try:
        return (expiry, int(float(strike)), type_word)
    except (TypeError, ValueError):
        return None


def _l1(row: Any) -> dict[str, Any]:
    """The four numbers a fill can be made of, plus how old the row is."""
    if not isinstance(row, dict):
        return {}
    mono = row.get("recv_mono")
    age_s = round(time.monotonic() - float(mono), 2) if isinstance(mono, (int, float)) else None
    return {
        "ltp": row.get("ltp"),
        "bid": row.get("bid"),
        "ask": row.get("ask"),
        "ladder_status": row.get("ladder_status"),
        "age_s": age_s,
        "exchange_ts": row.get("timestamp"),
    }


def _delta(primary: dict[str, Any], secondary: dict[str, Any]) -> dict[str, Any]:
    """Primary minus secondary for the side a fill would cross."""
    out: dict[str, Any] = {}
    for field in ("ltp", "bid", "ask"):
        try:
            first = float(primary.get(field) or 0.0)
            second = float(secondary.get(field) or 0.0)
        except (TypeError, ValueError):
            out[field] = None
            continue
        out[field] = round(first - second, 4) if first and second else None
    return out


def _shadow_venues(env: Optional[dict[str, str]] = None) -> list[str]:
    """Parse ``SHADOW_VENUES`` into a list of venue names."""
    source = os.environ if env is None else env
    raw = source.get(SHADOW_VENUES_ENV, DEFAULT_SHADOW_VENUES)
    return [v.strip().lower() for v in raw.split(",") if v.strip()]


# ---------------------------------------------------------------------------
# The shadow
# ---------------------------------------------------------------------------


class CrossBrokerShadow:
    """Mirror the primary venue's live option set on one witness broker.

    Uses the witness broker's own WebSocket infrastructure
    (``subscribe_tokens_ws`` / ``get_ws_quote`` / ``ws_subscribed_tokens``)
    rather than creating a separate socket.  This means the shadow shares
    the broker's connection with any other consumer, which is correct: the
    broker's WS feed is designed for multiple subscriptions.

    Roles, not literals: the row schema labels its two sides ``primary`` /
    ``secondary`` with the actual venue names.
    """

    def __init__(
        self,
        underlying: str,
        chain_provider: Any,
        witness_broker: Any,
        *,
        interval_s: float = DEFAULT_INTERVAL_S,
        primary_venue: str = "",
        secondary_venue: str = "",
    ) -> None:
        self.underlying = str(underlying).upper()
        self._provider = chain_provider
        self._witness = witness_broker
        self.primary_venue = _venue(primary_venue) or _venue_of(chain_provider)
        self.secondary_venue = _venue(secondary_venue) or _venue(
            getattr(witness_broker, "broker_name", "")
        )
        self._interval_s = float(interval_s)
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        #: primary token → witness instrument key, for the contracts mapped so far.
        self._pairs: dict[str, str] = {}
        self._unmapped: set[str] = set()
        self._terms: dict[tuple[date, int, str], str] = {}
        self._terms_next_try_mono = 0.0
        self.switches = 0
        self.last_error: Optional[str] = None
        self._witness_loss_reported = False

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run,
            name=f"shadow-{self.secondary_venue}-{self.underlying}",
            daemon=True,
        )
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._thread = None

    def _run(self) -> None:
        time.sleep(_FIRST_SWEEP_DELAY_S)
        while not self._stop.is_set():
            try:
                self.reconcile()
                self.sweep()
                self._witness_loss_reported = False
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"{type(exc).__name__}: {exc}"
                logger.debug(
                    "shadow %s pass failed for %s", self.secondary_venue, self.underlying,
                    exc_info=True,
                )
                self._report_witness_loss(exc)
            self._stop.wait(self._interval_s)

    def _report_witness_loss(self, exc: BaseException) -> None:
        """Witness loss costs one log line and never a halt."""
        if self._witness_loss_reported:
            return
        self._witness_loss_reported = True
        try:
            from backtest.forward.feed_quality import FEED_ROLE_WITNESS, report_feed_loss

            report_feed_loss(
                FEED_ROLE_WITNESS,
                self.secondary_venue,
                self.underlying,
                f"{type(exc).__name__}: {exc}",
            )
        except Exception:  # noqa: BLE001
            logger.debug("witness loss report failed", exc_info=True)

    # -- witness broker accessors ---------------------------------------------

    def _witness_token(self) -> Optional[str]:
        """The witness broker's session token, or None when logged out."""
        getter = getattr(self._witness, "get_session_token", None)
        if not callable(getter):
            return None
        token = getter()
        return str(token) if token else None

    def _witness_chain(self, underlying: str) -> list[Any]:
        """The witness broker's option contracts for ``underlying``.

        Tries ``get_option_chain(underlying)`` — the mStock/Upstox signature.
        Brokers with a different signature (Dhan) return an empty list and
        the shadow stays inert until a compatible method is added.
        """
        getter = getattr(self._witness, "get_option_chain", None)
        if not callable(getter):
            return []
        try:
            return list(getter(underlying))
        except TypeError:
            return []

    def _witness_subscribe(self, keys: list[str]) -> bool:
        """Subscribe ``keys`` on the witness broker's WS feed.  Returns True on success."""
        subscribe_fn = getattr(self._witness, "subscribe_tokens_ws", None)
        if not callable(subscribe_fn) or not keys:
            return False
        try:
            subscribe_fn(keys, mode="full", wait_timeout=0.0)
            return True
        except Exception:  # noqa: BLE001
            logger.debug(
                "shadow %s subscribe failed for %d keys",
                self.secondary_venue, len(keys), exc_info=True,
            )
            return False

    def _witness_quote(self, instrument_key: str) -> Optional[dict[str, Any]]:
        """Read one quote from the witness broker's WS cache."""
        get_quote_fn = getattr(self._witness, "get_ws_quote", None)
        if not callable(get_quote_fn):
            return None
        try:
            return get_quote_fn(instrument_key, max_age_seconds=10.0)
        except Exception:  # noqa: BLE001
            logger.debug(
                "shadow %s quote read failed for key=%s",
                self.secondary_venue, instrument_key, exc_info=True,
            )
            return None

    # -- subscription set ----------------------------------------------------

    def _index_witness_terms(self) -> None:
        """(expiry, strike, type) → witness instrument key, rate-limited."""
        now = time.monotonic()
        if self._terms or now < self._terms_next_try_mono:
            return
        self._terms_next_try_mono = now + _TERMS_RETRY_S
        for contract in self._witness_chain(self.underlying) or []:
            key = _terms_key(contract)
            instrument_key = str(getattr(contract, "instrument_token", "") or "")
            if key is not None and instrument_key:
                self._terms.setdefault(key, instrument_key)
        if not self._terms:
            self.last_error = (
                f"{self.secondary_venue} master offered no contracts for this underlying"
            )
            logger.warning(
                "SHADOW_%s_INERT underlying=%s — %s",
                self.secondary_venue.upper(), self.underlying, self.last_error,
            )

    def live_tokens(self) -> list[str]:
        """The option tokens the primary currently holds a ladder for."""
        ring = getattr(self._provider, "hot_ring", None)
        getter = getattr(ring, "subscribed_tokens", None)
        if not callable(getter):
            return []
        return [str(token) for token in getter(self.underlying)]

    def reconcile(self) -> list[str]:
        """Map the live primary set onto witness keys and subscribe the new ones."""
        if self._witness_token() is None:
            return []
        self._index_witness_terms()
        wanted: dict[str, str] = {}
        for token in self.live_tokens()[:MAX_MIRRORED_KEYS]:
            contract = self._provider.contract_for(token)
            key = _terms_key(contract)
            instrument_key = self._terms.get(key) if key is not None else None
            if instrument_key is None:
                if token not in self._unmapped:
                    self._unmapped.add(token)
                    logger.info(
                        "SHADOW_UNMAPPED underlying=%s witness=%s token=%s — "
                        "the two brokers share no such contract",
                        self.underlying, self.secondary_venue, token,
                    )
                continue
            wanted[token] = instrument_key
        self._pairs = wanted
        keys = sorted(set(wanted.values()))
        if not keys:
            return []
        # Subscribe new keys on the witness broker's WS feed.  The broker's
        # subscribe_tokens_ws is idempotent — it only sends keys not already
        # held — so re-sending the full set each pass is safe.
        if self._witness_subscribe(keys):
            self.switches += 1
            logger.info(
                "SHADOW_%s_ON underlying=%s keys=%d — mirroring primary's ring, "
                "observe only",
                self.secondary_venue.upper(), self.underlying, len(keys),
            )
        return keys

    # -- the witness ---------------------------------------------------------

    def l1_for(self, token: str) -> Optional[dict[str, Any]]:
        """The witness broker's L1 for one primary ring token, or None."""
        instrument_key = self._pairs.get(str(token))
        if instrument_key is None:
            return None
        row = self._witness_quote(instrument_key)
        if row is None:
            return None
        out = _l1(row)
        if not out:
            return None
        out["broker"] = self.secondary_venue
        return out

    def sweep(self) -> int:
        """Write one ``shadow_diff`` row per mirrored contract. Returns rows written."""
        if not self._pairs:
            return 0
        written = 0
        for token, instrument_key in list(self._pairs.items()):
            try:
                contract = self._provider.contract_for(token)
                primary = _l1(self._provider.get_quote(token))
                secondary = _l1(self._witness_quote(instrument_key))
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"{type(exc).__name__}: {exc}"
                continue
            if not primary and not secondary:
                continue
            record_shadow_diff(
                {
                    "underlying": self.underlying,
                    "token": token,
                    "symbol": getattr(contract, "trading_symbol", None),
                    "secondary_key": instrument_key,
                    "expiry": str(getattr(contract, "expiry", "") or ""),
                    "strike": _scalar(getattr(contract, "strike", None)),
                    "option_type": str(
                        getattr(getattr(contract, "option_type", None), "value", None)
                        or getattr(contract, "option_type", "")
                        or ""
                    ),
                    "primary_venue": self.primary_venue,
                    "secondary_venue": self.secondary_venue,
                    "primary": primary,
                    "secondary": secondary,
                    "delta": _delta(primary, secondary),
                    "secondary_connected": self._witness_token() is not None,
                }
            )
            written += 1
        return written


# ---------------------------------------------------------------------------
# Module facade
# ---------------------------------------------------------------------------


def shadow_enabled(env: Optional[dict[str, str]] = None) -> bool:
    """On with the capture flag; ``SHADOW_UPSTOX_DEPTH=0`` turns the mirror off."""
    source = os.environ if env is None else env
    if str(source.get("SHADOW_UPSTOX_DEPTH", "")).strip().lower() in {"0", "false", "off", "no"}:
        return False
    from backtest.data.feed_depth_recorder import flag_enabled

    return flag_enabled(source)


def maybe_start(
    chain_provider: Any, underlying: str, *, source: str = ""
) -> dict[str, CrossBrokerShadow]:
    """Start shadows for ``underlying`` on every configured witness venue.

    Called from the feed registry when a live option chain provider is built.
    Returns a dict of ``{witness_venue: CrossBrokerShadow}`` for the venues
    that were started (or already running).  Empty when capture is off or
    every configured witness matches the primary (self-mirror).
    """
    key = str(underlying).upper()
    if not shadow_enabled():
        return {}
    primary_venue = _venue(source) or _venue_of(chain_provider)
    venues = _shadow_venues()
    # B5: skip any witness that matches the primary.
    witnesses = [v for v in venues if not mirrors_itself(primary_venue, v)]
    if not witnesses:
        logger.info(
            "SHADOW_SELF_MIRROR underlying=%s primary=%s venues=%s — the live "
            "feed is already the would-be witness, so there is no second broker "
            "to mirror onto",
            key, primary_venue, venues,
        )
        return {}

    result: dict[str, CrossBrokerShadow] = {}
    for venue in witnesses:
        with _ACTIVE_LOCK:
            existing = _ACTIVE.get(key, {}).get(venue)
            if existing is not None:
                result[venue] = existing
                continue
        try:
            from backtest.brokers.session_manager import get_session_manager

            manager = get_session_manager()
            broker = manager.get_broker(venue)

            shadow = CrossBrokerShadow(
                key,
                chain_provider,
                broker,
                primary_venue=primary_venue,
                secondary_venue=venue,
            )
            with _ACTIVE_LOCK:
                venue_map = _ACTIVE.setdefault(key, {})
                rival = venue_map.setdefault(venue, shadow)
                if rival is not shadow:
                    result[venue] = rival
                    continue
            shadow.start()
            result[venue] = shadow
            if shadow._witness_token() is None:
                logger.info(
                    "SHADOW_%s_WAITING underlying=%s — no %s session yet, so the "
                    "shadow opens itself once one is logged in",
                    venue.upper(), key, venue,
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("shadow %s feed could not start for %s: %s", venue, key, exc)
    return result


def active() -> dict[str, dict[str, CrossBrokerShadow]]:
    """All running shadows: ``{underlying: {venue: shadow}}``."""
    with _ACTIVE_LOCK:
        return {k: dict(v) for k, v in _ACTIVE.items()}


def active_for(underlying: str) -> dict[str, CrossBrokerShadow]:
    """Shadows running for one underlying: ``{venue: shadow}``."""
    with _ACTIVE_LOCK:
        return dict(_ACTIVE.get(str(underlying).upper(), {}))


def reset() -> None:
    """Close and forget every shadow."""
    with _ACTIVE_LOCK:
        all_shadows = [s for venues in _ACTIVE.values() for s in venues.values()]
        _ACTIVE.clear()
    for shadow in all_shadows:
        shadow.close()


__all__ = [
    "CrossBrokerShadow",
    "DEFAULT_SHADOW_VENUES",
    "SHADOW_VENUES_ENV",
    "active",
    "active_for",
    "maybe_start",
    "mirrors_itself",
    "reset",
    "shadow_enabled",
]
