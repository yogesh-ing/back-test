"""Dhan broker — generic auth contract (BrokerAuthBase) implementation.

Auth flow (from the official DhanHQ Python SDK, reference-code/DhanHQ-py-main):

    POST https://auth.dhan.co/app/generateAccessToken
         ?dhanClientId=<client-id>&pin=<pin>&totp=<totp>
    → ``{"accessToken": "...", "expiryTime": "...", ...}`` (token + ISO expiry)

Unlike mStock's two-step flow, Dhan is a SINGLE call: client-id + PIN + TOTP
together mint the access token. To keep the UI and the
:class:`~backtest.brokers.session_manager.BrokerSessionManager` contract
identical across brokers, we split it across the two standard steps:

* ``login(client_id, pin)`` — validates shape only (no network call); sets a
  temp auth context so ``verify_totp`` can proceed.
* ``verify_totp(totp)`` — performs the actual ``generateAccessToken`` call.

Security invariants (same as MStockBroker):

* the PIN is used for the token call and immediately discarded — never
  stored, logged, or echoed in any response;
* the raw access token never appears in any return value of the contract
  methods (only ``get_session_token()``, consumed by the session manager);
* all session state is in-memory only.

The Dhan *data* API key (``DHAN_API_KEY``) is configured server-side in
``.env`` as a placeholder — the client-id and PIN arrive at runtime from the
login form, never from the environment.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable

import requests

from backtest.brokers.base import (
    STATUS_AUTHENTICATED,
    STATUS_EXPIRED,
    STATUS_EXPIRING_SOON,
    STATUS_UNAUTHENTICATED,
    BrokerAuthBase,
    BrokerOrder,
    BrokerOrderBase,
    BrokerOrderId,
    BrokerPosition,
    BrokerPositionUnavailable,
    MarginInfo,
)

__all__ = ["DhanBroker", "DhanAuthError", "DhanOrderError"]

logger = logging.getLogger("backtest.brokers.dhan")

# Dhan auth + data API endpoints (DhanHQ v2).
_AUTH_BASE_URL = "https://auth.dhan.co"
_GENERATE_TOKEN_PATH = "/app/generateAccessToken"

# Order lifecycle endpoints (DhanHQ v2 REST — Phase C, closes F-12).
_API_BASE_URL = "https://api.dhan.co/v2"
_ORDERS_PATH = "/orders"
_MARGIN_PATH = "/margincalculator"

# Portfolio, funds, option chain, historical data endpoints (DhanHQ v2).
_FUND_LIMIT_PATH = "/fundlimit"
_HOLDINGS_PATH = "/holdings"
_POSITIONS_PATH = "/positions"
_TRADES_PATH = "/trades"
_KILLSWITCH_PATH = "/killswitch"
_OPTION_CHAIN_PATH = "/optionchain"
_EXPIRY_LIST_PATH = "/optionchain/expirylist"
_HISTORICAL_DAILY_PATH = "/charts/historical"

# Risk / ops / execution endpoints (DhanHQ v2 — live trading critical).
_PNL_EXIT_PATH = "/pnlExit"
_LEDGER_PATH = "/ledger"
_MARGIN_MULTI_PATH = "/margincalculator/multi"
_POSITIONS_CONVERT_PATH = "/positions/convert"

# Instrument master (symbol → securityId). The compact scrip master is a
# public CSV; downloaded lazily ONLY when an order references a symbol not
# covered by the DHAN_SECURITY_IDS env override.
_SCRIP_MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"

# Dhan order statuses that mean "no more fills will come".
_DHAN_TERMINAL_STATUSES = {"TRADED", "REJECTED", "CANCELLED", "EXPIRED"}

# Fallback session lifetime when the API response carries no expiry hint.
# Dhan access tokens are typically valid for the trading day (24h nominal);
# override via DHAN_SESSION_TTL_MINUTES in .env.
DEFAULT_SESSION_TTL_MINUTES = 390.0

# PRD session state machine: "expiring_soon" inside the last 30 minutes.
EXPIRING_SOON_WINDOW_MINUTES = 30.0

_TOTP_PATTERN = re.compile(r"\d{6}")
_PIN_PATTERN = re.compile(r"\d{4,6}")
_MAX_MESSAGE_LEN = 200


class DhanAuthError(Exception):
    """Dhan rejected the request (bad client-id, bad PIN, bad TOTP)."""


class DhanOrderError(RuntimeError):
    """Dhan rejected an order call (place/modify/cancel/book/margin)."""


# Process-wide scrip-master cache: symbol (upper) → securityId. Downloaded at
# most once per process; an order for an unmapped symbol fails closed.
_SCRIP_MASTER_CACHE: dict[str, str] | None = None


def _load_scrip_master(timeout: float = 30.0) -> dict[str, str]:
    """Download + parse the Dhan compact scrip master (NSE equity rows).

    Returns ``{trading_symbol: security_id}``. Cached per process — the CSV
    is a few MB and changes at most daily. A download failure returns an
    empty map (the caller then fails closed for unmapped symbols with a
    message pointing at the ``DHAN_SECURITY_IDS`` override).
    """
    global _SCRIP_MASTER_CACHE
    if _SCRIP_MASTER_CACHE is not None:
        return _SCRIP_MASTER_CACHE
    url = os.getenv("DHAN_SCRIP_MASTER_URL", _SCRIP_MASTER_URL)
    mapping: dict[str, str] = {}
    try:
        resp = requests.get(url, timeout=timeout)
        resp.raise_for_status()
        reader = csv.DictReader(io.StringIO(resp.text))
        for row in reader:
            exch = (row.get("SEM_EXM_EXCH_ID") or row.get("EXCH_ID") or "").strip().upper()
            segment = (row.get("SEM_SEGMENT") or row.get("SEGMENT") or "").strip().upper()
            instrument = (
                (row.get("SEM_INSTRUMENT_NAME") or row.get("INSTRUMENT") or "").strip().upper()
            )
            if exch != "NSE" or segment not in ("E", "EQ", "EQUITY"):
                continue
            if instrument and instrument not in ("EQUITY", "ES"):
                continue
            sym = (row.get("SEM_TRADING_SYMBOL") or row.get("SYMBOL_NAME") or "").strip().upper()
            sec_id = (row.get("SEM_SMST_SECURITY_ID") or row.get("SECURITY_ID") or "").strip()
            if sym and sec_id and sym not in mapping:
                mapping[sym] = sec_id
        logger.info("Dhan scrip master loaded: %s NSE equity symbols", len(mapping))
    except requests.RequestException as exc:
        logger.warning("Dhan scrip master download failed: %s", exc)
    _SCRIP_MASTER_CACHE = mapping
    return mapping


def _rejection_reason(payload: Any) -> str | None:
    """Extract a user-facing rejection reason from a Dhan payload, if any."""
    if not isinstance(payload, dict):
        return None
    for key in ("errorMessage", "error_message", "error", "message", "remarks"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:_MAX_MESSAGE_LEN]
    return None


class DhanBroker(BrokerAuthBase, BrokerOrderBase):
    """Dhan implementation of the generic two-step auth contract.

    State held in-memory only; lost on restart by design (same as mStock).
    The temp auth context between ``login()`` and ``verify_totp()`` holds
    server-returned data only — never the PIN.
    """

    broker_name = "dhan"
    broker_display_name = "Dhan"

    def __init__(
        self,
        session_ttl_minutes: float | None = None,
        http_timeout: float = 10.0,
    ) -> None:
        self._access_token: str | None = None
        self._expires_at: datetime | None = None
        self._temp_auth_context: dict[str, Any] | None = None
        self._temp_username: str | None = None
        self._temp_pin: str | None = None
        if session_ttl_minutes is None:
            try:
                session_ttl_minutes = float(
                    os.getenv("DHAN_SESSION_TTL_MINUTES", DEFAULT_SESSION_TTL_MINUTES)
                )
            except (TypeError, ValueError):
                session_ttl_minutes = DEFAULT_SESSION_TTL_MINUTES
        self._session_ttl = timedelta(minutes=max(session_ttl_minutes, 0.0))
        self._http_timeout = http_timeout
        # Transient single-request retry guard (same live-session lesson as
        # mStock: one retry on transient network failures).
        self._retries = 1
        # Order contract (Phase C): the client id every /v2 order call must
        # carry; kept after verify_totp, env-fallback for restored sessions.
        self._client_id: str | None = None
        # symbol (upper) → Dhan securityId, resolved lazily (env override
        # first, scrip master download as fallback) and cached per instance.
        self._order_security_ids: dict[str, str] = {}
        # WebSocket market depth feed (attached on login, socket opened lazily
        # on the first subscription — same pattern as Upstox/mStock).
        self._ws_feed: Any = None
        self._ws_subscribed_tokens: set[str] = set()
        self._ws_token_modes: dict[str, str] = {}
        self._ws_reinit_listeners: list[Callable[[], None]] = []
        self._ws_tick_listeners: list[Callable[[dict[str, dict]], None]] = []
        self._ws_lock = threading.RLock()
        self._ws_started: bool = False

    # ------------------------------------------------------------------
    # Step 1 — credentials (client-id + PIN; local validation only)
    # ------------------------------------------------------------------

    def login(self, username: str, password: str) -> dict[str, Any]:
        """Validate client-id + PIN shape; defer the token call to TOTP.

        Dhan's ``generateAccessToken`` needs client-id + PIN + TOTP in one
        request, so step 1 only validates and parks the credentials in a
        temp auth context (discarded on failure/logout/TOTP success).
        """
        client_id = (username or "").strip()
        pin = password or ""
        if not client_id or not pin:
            return self._login_failure("Dhan client ID and PIN are required")
        if not _PIN_PATTERN.fullmatch(pin):
            return self._login_failure("PIN must be 4–6 digits")

        # Validate server-side config presence early so the user gets a
        # clear message instead of a mystery TOTP failure.
        if not self._api_key_available():
            return self._login_failure(
                "Dhan data API access is not configured on the server (DHAN_API_KEY)"
            )

        # Parked ONLY for the duration of the TOTP step; cleared on success,
        # failure, and logout. Never logged.
        self._temp_username = client_id
        self._temp_pin = pin
        self._temp_auth_context = {"received_at": self._now().isoformat()}
        return {
            "success": True,
            "message": "Credentials accepted — enter the code from your authenticator app",
            "requires_totp": True,
        }

    # ------------------------------------------------------------------
    # Step 2 — TOTP (the actual token call)
    # ------------------------------------------------------------------

    def verify_totp(
        self,
        totp_code: str,
        client_id: str | None = None,
        pin: str | None = None,
    ) -> dict[str, Any]:
        """Call Dhan's ``generateAccessToken`` with client-id + PIN + TOTP.

        Two-step flow: login() parks client_id+PIN in temp context; this
        method reads them from there. Single-step flow (UI): credentials are
        passed directly as ``client_id``/``pin`` arguments when no context is
        parked. Either way, all three go to generateAccessToken in one call.

        On success the access token and expiry are stored in memory and any
        temp context (including the PIN) is cleared. On a rejected code the
        temp context is kept so the user can retry without re-entering the PIN.
        """
        code = (totp_code or "").strip()
        if not _TOTP_PATTERN.fullmatch(code):
            return {
                "success": False,
                "message": "Enter the 6-digit code from your authenticator app",
                "expires_at": "",
            }

        # Resolve client_id + PIN: parked context (two-step) or direct args (single-step).
        parked = self._temp_auth_context is not None
        if parked:
            cid = (self._temp_username or "").strip()
            pcode = self._temp_pin or ""
        else:
            cid = (client_id or "").strip()
            pcode = pin or ""

        if not cid or not pcode:
            return {
                "success": False,
                "message": "Client ID and PIN are required",
                "expires_at": "",
            }

        try:
            payload = self._generate_token(cid, pcode, code)
        except DhanAuthError as exc:
            return {"success": False, "message": str(exc), "expires_at": ""}
        except requests.RequestException:
            logger.warning("Dhan token request failed (network error)")
            return {
                "success": False,
                "message": "Could not reach Dhan — check your connection and try again",
                "expires_at": "",
            }

        token = self._extract_token(payload)
        if not token:
            return {
                "success": False,
                "message": "Dhan did not return an access token",
                "expires_at": "",
            }

        expires_at = self._compute_expiry(payload)
        self._access_token = token
        self._expires_at = expires_at
        # Phase C: order calls need dhanClientId — keep it past the handshake
        # (it is an account identifier, not a secret credential like the PIN).
        self._client_id = cid
        if parked:
            self._temp_auth_context = None
            self._temp_username = None
            self._temp_pin = None
        logger.info("Dhan session established (expires at %s)", expires_at.isoformat())
        self._init_websocket_feed()
        return {
            "success": True,
            "message": "Dhan session established",
            "expires_at": expires_at.isoformat(),
        }

    # ------------------------------------------------------------------
    # Status / teardown
    # ------------------------------------------------------------------

    def get_session_status(self) -> dict[str, Any]:
        """Compute session status from the in-memory expiry (same machine as mStock)."""
        if not self._access_token or self._expires_at is None:
            return {
                "status": STATUS_UNAUTHENTICATED,
                "expires_at": None,
                "broker": self.broker_name,
            }

        remaining = self._expires_at - self._now()
        if remaining <= timedelta(0):
            status = STATUS_EXPIRED
        elif remaining <= timedelta(minutes=EXPIRING_SOON_WINDOW_MINUTES):
            status = STATUS_EXPIRING_SOON
        else:
            status = STATUS_AUTHENTICATED
        return {
            "status": status,
            "expires_at": self._expires_at.isoformat(),
            "broker": self.broker_name,
        }

    def get_session_token(self) -> str | None:
        """Raw access token — backend use only (session manager / engine)."""
        if self._access_token and self._expires_at and self._now() < self._expires_at:
            return self._access_token
        return None

    def restore_session(self, token: str, expires_at: Any) -> None:
        """Seed the in-memory session from a remembered token (remember-session).

        Coerce the expiry to naive-local (the convention of ``_now`` and
        ``_compute_expiry``): the remember-session store returns aware
        datetimes, and mixing them with the naive clock raises TypeError in
        ``get_session_status`` — which blanks the header broker strip.
        """
        if isinstance(expires_at, str):
            expires_at = datetime.fromisoformat(expires_at)
        if expires_at is not None and expires_at.tzinfo is not None:
            expires_at = expires_at.astimezone().replace(tzinfo=None)
        self._access_token = token
        self._expires_at = expires_at
        self._temp_auth_context = None
        logger.info("Dhan session restored from remembered token (expires %s)", expires_at)
        self._init_websocket_feed()

    def logout(self) -> None:
        """Clear all in-memory session state (token, expiry, temp context)."""
        had_session = self._access_token is not None
        self._access_token = None
        self._expires_at = None
        self._temp_auth_context = None
        self._temp_username = None
        self._temp_pin = None
        self._teardown_websocket_feed()
        if had_session:
            logger.info("Dhan session cleared (logout)")

    # ------------------------------------------------------------------
    # Order lifecycle contract (Phase C — closes F-12)
    #
    # DhanHQ v2 REST: JSON bodies, `access-token` header, and every call
    # carries `dhanClientId`. Fail-closed: no authenticated session → raise
    # before any bytes leave the process (never half-send).
    # ------------------------------------------------------------------

    def place_order(self, order: BrokerOrder) -> BrokerOrderId:
        """Place ``order`` — ``POST /v2/orders`` (JSON packet).

        Returns the broker's order id (what modify/cancel reference).
        ``order.client_order_id`` is sent as ``correlationId`` (Dhan echoes
        it back on the order book — the idempotency/audit key).
        """
        payload = self._api_request(
            "POST", _ORDERS_PATH, json_body=self._map_order_to_broker_payload(order)
        )
        order_id = self._extract_order_id(payload)
        if order_id is None:
            raise DhanOrderError("Dhan did not return an order id for the placed order")
        logger.info("Dhan order placed: %s %s x%s", order.side, order.symbol, order.quantity)
        return BrokerOrderId(order_id)

    def modify_order(self, order: BrokerOrder) -> None:
        """Amend an open order — ``PUT /v2/orders/{order-id}``."""
        broker_order_id = self._require_broker_order_id(order)
        body = {
            "dhanClientId": self._require_client_id(),
            "orderId": broker_order_id,
            "orderType": self._map_order_type(order.order_type),
            "quantity": int(order.quantity),
            "price": float(order.limit_price) if order.limit_price is not None else 0.0,
            "disclosedQuantity": 0,
            "triggerPrice": 0.0,
            "validity": "DAY",
        }
        self._api_request("PUT", f"{_ORDERS_PATH}/{broker_order_id}", json_body=body)

    def cancel_order(self, order: BrokerOrder) -> None:
        """Cancel an open order — ``DELETE /v2/orders/{order-id}``."""
        broker_order_id = self._require_broker_order_id(order)
        self._api_request("DELETE", f"{_ORDERS_PATH}/{broker_order_id}")

    def get_order_book(self) -> list[BrokerOrder]:
        """Every order Dhan currently knows — ``GET /v2/orders``."""
        return [self._order_from_row(row) for row in self._fetch_order_rows()]

    def poll_fill(self, broker_order_id: Any) -> dict[str, Any] | None:
        """Poll one order's fill — for :class:`BrokerFillProvider` (ticket #8).

        Same contract as :meth:`MStockBroker.poll_fill`: a normalized fill
        row (keys :meth:`Fill.from_broker` understands) once the order has
        actually traded, ``None`` while it is still open/pending. A partial
        fill reports the FILLED quantity at the average traded price, never
        the requested quantity. Unknown id → ``None`` (not-yet-filled).
        """
        target = str(broker_order_id)
        for row in self._fetch_order_rows():
            if str(row.get("orderId") or row.get("order_id")) != target:
                continue
            status = str(row.get("orderStatus") or row.get("status") or "").upper()
            filled = row.get("filledQty", row.get("filled_quantity"))
            try:
                filled_qty = int(filled) if filled is not None else 0
            except (TypeError, ValueError):
                filled_qty = 0
            if filled_qty <= 0 and status != "TRADED":
                return None  # open or otherwise not executed — no fill yet
            price = row.get("averageTradedPrice")
            if price in (None, "", 0):
                price = row.get("price")
            fill_row = {
                "tradingsymbol": row.get("tradingSymbol") or row.get("tradingsymbol"),
                "transaction_type": row.get("transactionType") or row.get("transaction_type"),
                "quantity": filled_qty or row.get("quantity"),
                "filled_quantity": filled_qty or row.get("quantity"),
                "price": price,
                "order_id": row.get("orderId") or row.get("order_id"),
            }
            logger.info("Dhan order %s polled: %s", target, status)
            return fill_row
        return None

    def calculate_order_margin(self, order: BrokerOrder) -> MarginInfo:
        """Pre-trade margin check — ``POST /v2/margincalculator`` (JSON)."""
        body = {
            "dhanClientId": self._require_client_id(),
            "exchangeSegment": self._map_exchange_segment(order),
            "transactionType": (order.side or "BUY").upper(),
            "quantity": int(order.quantity),
            "productType": self._map_product(order.product),
            "securityId": self._security_id_for_order(order.symbol),
            "price": float(order.limit_price) if order.limit_price is not None else 0.0,
        }
        payload = self._api_request("POST", _MARGIN_PATH, json_body=body)
        data = payload if isinstance(payload, dict) else {}
        inner = data.get("data") if isinstance(data.get("data"), dict) else {}

        def _num(*keys: str) -> float | None:
            for key in keys:
                value = data.get(key)
                if value is None:
                    value = inner.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    return float(value)
            return None

        initial = _num("totalMargin", "total_margin", "margin")
        available = _num("availableBalance", "available_balance")
        insufficient = _num("insufficientBalance", "insufficient_balance")
        if initial is None:
            raise DhanOrderError("Dhan margin response carried no margin amount")
        if insufficient is not None:
            funded = insufficient <= 0
        else:
            funded = (available is None) or (available >= initial)
        return MarginInfo(
            initial_margin=initial,
            maintenance_margin=initial,
            available_margin=available,
            is_funded=funded,
        )

    def get_positions(self) -> list[BrokerPosition]:
        """Every position Dhan currently holds — ``GET /v2/positions``.

        Signed net quantity per contract. A venue that cannot be asked (bad
        payload, network error) raises :class:`BrokerPositionUnavailable` —
        never an empty list that would reconcile a real position away.
        """
        try:
            payload = self._api_request("GET", _POSITIONS_PATH)
        except DhanOrderError as exc:
            raise BrokerPositionUnavailable(f"Dhan positions call failed: {exc}") from exc
        rows = self._extract_data_rows(payload)
        positions: list[BrokerPosition] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            symbol = row.get("tradingSymbol") or row.get("securityId") or ""
            net_qty = row.get("netQty") or row.get("netQuantity") or 0
            try:
                net_qty = int(net_qty)
            except (TypeError, ValueError):
                net_qty = 0
            avg_price = row.get("costPrice") or row.get("averagePrice")
            try:
                avg_price = float(avg_price) if avg_price is not None else None
            except (TypeError, ValueError):
                avg_price = None
            exchange = row.get("exchangeSegment", "NSE")
            product = row.get("productType", "PAPER")
            positions.append(BrokerPosition(
                symbol=str(symbol),
                net_quantity=net_qty,
                average_price=avg_price,
                exchange=str(exchange),
                product=str(product),
            ))
        return positions

    # ------------------------------------------------------------------
    # Portfolio / funds / option chain / historical data (DhanHQ v2)
    # ------------------------------------------------------------------

    def get_fund_limits(self) -> dict[str, Any]:
        """Account fund limits — ``GET /v2/fundlimit``.

        Returns a dict with balance, margin utilised, collateral, etc.
        """
        return self._api_request("GET", _FUND_LIMIT_PATH)

    def get_holdings(self) -> list[dict[str, Any]]:
        """Every holding in the demat account — ``GET /v2/holdings``.

        Returns the raw list of holding dicts from Dhan's response.
        """
        payload = self._api_request("GET", _HOLDINGS_PATH)
        return self._extract_data_rows(payload)

    def get_trade_book(self, order_id: str | None = None) -> list[dict[str, Any]]:
        """Trade book entries — ``GET /v2/trades`` (or ``/v2/trades/{orderId}``).

        Parameters
        ----------
        order_id:
            When supplied, only trades for that order are returned.
        """
        path = f"{_TRADES_PATH}/{order_id}" if order_id else _TRADES_PATH
        payload = self._api_request("GET", path)
        return self._extract_data_rows(payload)

    def get_killswitch_status(self) -> dict[str, Any]:
        """Trader kill-switch status — ``GET /v2/killswitch``.

        Returns a dict describing whether the kill switch is active.
        """
        return self._api_request("GET", _KILLSWITCH_PATH)

    def get_option_chain(
        self,
        under_security_id: str,
        under_exchange_segment: str,
        expiry: str,
    ) -> dict[str, Any]:
        """Option chain for an underlying — ``POST /v2/optionchain``.

        Parameters
        ----------
        under_security_id:
            Security ID of the underlying (e.g. NIFTY index).
        under_exchange_segment:
            Exchange segment of the underlying (e.g. ``IDX_I``).
        expiry:
            Expiry date string in ``DD-MMM-YYYY`` format.
        """
        body = {
            "UnderlyingScrip": int(under_security_id),
            "UnderlyingSeg": under_exchange_segment,
            "Expiry": expiry,
        }
        return self._api_request("POST", _OPTION_CHAIN_PATH, json_body=body)

    def get_expiry_list(
        self,
        under_security_id: str,
        under_exchange_segment: str,
    ) -> list[str]:
        """Expiry dates for an underlying — ``POST /v2/optionchain/expirylist``.

        Returns a list of expiry date strings.
        """
        body = {
            "UnderlyingScrip": int(under_security_id),
            "UnderlyingSeg": under_exchange_segment,
        }
        payload = self._api_request("POST", _EXPIRY_LIST_PATH, json_body=body)
        rows = self._extract_data_rows(payload)
        return [row.get("expiry", "") for row in rows if isinstance(row, dict)]

    def get_historical_daily_data(
        self,
        security_id: str,
        exchange_segment: str,
        instrument_type: str,
        from_date: str,
        to_date: str,
        expiry_code: int = 0,
        oi: bool = False,
    ) -> dict[str, Any]:
        """Historical daily OHLC candles — ``POST /v2/charts/historical``.

        Parameters
        ----------
        security_id:
            Dhan security ID of the instrument.
        exchange_segment:
            Exchange segment (e.g. ``NSE_EQ``, ``IDX_I``).
        instrument_type:
            Instrument type (e.g. ``EQUITY``, ``INDEX``).
        from_date / to_date:
            Date range in ``YYYY-MM-DD`` format.
        expiry_code:
            Expiry code for options (0=near, 1=next, 2=far, 3=farther).
        oi:
            When True, includes open interest data.
        """
        body = {
            "securityId": str(security_id),
            "exchangeSegment": exchange_segment,
            "instrument": instrument_type,
            "expiryCode": expiry_code,
            "oi": "True" if oi else "False",
            "fromDate": from_date,
            "toDate": to_date,
        }
        return self._api_request("POST", _HISTORICAL_DAILY_PATH, json_body=body)

    # ------------------------------------------------------------------
    # Risk / ops / execution — live trading critical (DhanHQ v2)
    # ------------------------------------------------------------------

    def activate_killswitch(self) -> dict[str, Any]:
        """Activate the trader kill switch — ``POST /v2/killswitch``.

        When active, Dhan rejects all new order placements. This is the
        emergency stop: call it before flattening positions if the venue
        is misbehaving.
        """
        return self._api_request(
            "POST", f"{_KILLSWITCH_PATH}?killSwitchStatus=ACTIVATE"
        )

    def deactivate_killswitch(self) -> dict[str, Any]:
        """Deactivate the trader kill switch — ``POST /v2/killswitch``.

        Re-enables order placement after the emergency is resolved.
        """
        return self._api_request(
            "POST", f"{_KILLSWITCH_PATH}?killSwitchStatus=DEACTIVATE"
        )

    def set_pnl_exit(
        self,
        profit_value: float,
        loss_value: float,
        product_type: list[str] | None = None,
        enable_kill_switch: bool = False,
    ) -> dict[str, Any]:
        """Set P&L exit thresholds — ``POST /v2/pnlExit``.

        When the combined P&L of the specified product types crosses
        ``profit_value`` or ``loss_value``, Dhan auto-flattens. If
        ``enable_kill_switch`` is True, the kill switch is also activated.

        Parameters
        ----------
        profit_value:
            Profit threshold in rupees to trigger auto-exit.
        loss_value:
            Loss threshold (positive number) in rupees to trigger auto-exit.
        product_type:
            Product types to monitor (e.g. ``["INTRADAY", "CNC"]``).
            Defaults to all.
        enable_kill_switch:
            When True, also activate the kill switch on trigger.
        """
        body: dict[str, Any] = {
            "profitValue": float(profit_value),
            "lossValue": float(loss_value),
            "enableKillSwitch": "True" if enable_kill_switch else "False",
        }
        if product_type:
            body["productType"] = product_type
        return self._api_request("POST", _PNL_EXIT_PATH, json_body=body)

    def get_pnl_exit(self) -> dict[str, Any]:
        """Get current P&L exit settings — ``GET /v2/pnlExit``."""
        return self._api_request("GET", _PNL_EXIT_PATH)

    def stop_pnl_exit(self) -> dict[str, Any]:
        """Remove P&L exit thresholds — ``DELETE /v2/pnlExit``."""
        return self._api_request("DELETE", _PNL_EXIT_PATH)

    def exit_all_positions(self) -> dict[str, Any]:
        """Emergency flatten — ``DELETE /v2/positions``.

        Closes every open position across all product types. This is
        the nuclear option: use only when the system must halt immediately.
        """
        return self._api_request("DELETE", _POSITIONS_PATH)

    def get_ledger_report(self, from_date: str, to_date: str) -> dict[str, Any]:
        """Ledger report for a date range — ``GET /v2/ledger``.

        Parameters
        ----------
        from_date / to_date:
            Date range in ``YYYY-MM-DD`` format.
        """
        path = f"{_LEDGER_PATH}?from-date={from_date}&to-date={to_date}"
        return self._api_request("GET", path)

    def multi_margin_calculator(
        self,
        scrip_list: list[dict[str, Any]],
        include_position: bool = False,
        include_order: bool = False,
    ) -> dict[str, Any]:
        """Multi-leg margin calculator — ``POST /v2/margincalculator/multi``.

        Computes combined SPAN + Exposure margin for a basket of legs.

        Parameters
        ----------
        scrip_list:
            List of leg dicts, each with keys:
            ``exchangeSegment``, ``transactionType``, ``quantity``,
            ``productType``, ``securityId``, ``price``, ``triggerPrice``.
        include_position:
            Include existing positions in the calculation.
        include_order:
            Include pending orders in the calculation.
        """
        body: dict[str, Any] = {
            "includePosition": "True" if include_position else "False",
            "includeOrder": "True" if include_order else "False",
            "scripList": scrip_list,
        }
        return self._api_request("POST", _MARGIN_MULTI_PATH, json_body=body)

    def convert_position(
        self,
        from_product_type: str,
        exchange_segment: str,
        position_type: str,
        security_id: str,
        convert_qty: int,
        to_product_type: str,
    ) -> dict[str, Any]:
        """Convert position product type — ``POST /v2/positions/convert``.

        Moves an open position from one product type to another (e.g.
        INTRADAY → CNC) without closing it.

        Parameters
        ----------
        from_product_type:
            Current product type (e.g. ``INTRADAY``).
        exchange_segment:
            Exchange segment (e.g. ``NSE_EQ``).
        position_type:
            ``LONG`` or ``SHORT``.
        security_id:
            Dhan security ID.
        convert_qty:
            Quantity to convert.
        to_product_type:
            Target product type (e.g. ``CNC``).
        """
        body: dict[str, Any] = {
            "fromProductType": from_product_type,
            "exchangeSegment": exchange_segment,
            "positionType": position_type.upper(),
            "securityId": str(security_id),
            "convertQty": int(convert_qty),
            "toProductType": to_product_type,
        }
        return self._api_request("POST", _POSITIONS_CONVERT_PATH, json_body=body)

    def get_trade_history(
        self,
        from_date: str,
        to_date: str,
        page_number: int = 0,
    ) -> list[dict[str, Any]]:
        """Paginated trade history — ``GET /v2/trades/{from}/{to}/{page}``.

        Parameters
        ----------
        from_date / to_date:
            Date range in ``YYYY-MM-DD`` format.
        page_number:
            Zero-based page index.
        """
        path = f"{_TRADES_PATH}/{from_date}/{to_date}/{page_number}"
        payload = self._api_request("GET", path)
        return self._extract_data_rows(payload)

    # ------------------------------------------------------------------
    # Order internals
    # ------------------------------------------------------------------

    def _require_order_session(self) -> str:
        """Valid access token or raise — order calls never half-send."""
        token = self.get_session_token()
        if not token:
            raise DhanOrderError(
                "No authenticated Dhan session — log in before placing orders (fail-closed)"
            )
        return token

    def _require_client_id(self) -> str:
        """The dhanClientId order calls must carry (env fallback for restored sessions)."""
        client_id = (self._client_id or os.getenv("DHAN_CLIENT_ID", "")).strip()
        if not client_id:
            raise DhanOrderError(
                "Dhan client id unknown — log in again or set DHAN_CLIENT_ID in .env"
            )
        return client_id

    @staticmethod
    def _require_broker_order_id(order: BrokerOrder) -> str:
        if order.broker_order_id is None or not str(order.broker_order_id):
            raise DhanOrderError("order has no broker_order_id — cannot modify/cancel")
        return str(order.broker_order_id)

    def _api_request(self, method: str, path: str, json_body: dict | None = None) -> Any:
        """One DhanHQ v2 REST call (single retry on transient network errors)."""
        token = self._require_order_session()
        client_id = self._require_client_id()
        url = f"{self._api_base_url()}{path}"
        headers = {
            "access-token": token,
            "client-id": client_id,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        # DhanHQ v2 requires dhanClientId in every POST/PUT body (the reference
        # SDK auto-injects it). Add it if the caller didn't already.
        if method in ("POST", "PUT") and isinstance(json_body, dict):
            json_body = dict(json_body)
            json_body.setdefault("dhanClientId", client_id)
        last_exc: Exception | None = None
        for attempt in range(self._retries + 1):
            try:
                resp = requests.request(
                    method, url, json=json_body, headers=headers, timeout=self._http_timeout
                )
            except requests.RequestException as exc:
                last_exc = exc
                logger.warning(
                    "Dhan %s %s failed (attempt %s): %s", method, path, attempt + 1, exc
                )
                continue
            if resp.status_code in (401, 403):
                raise DhanOrderError(
                    "Dhan rejected the request (session expired or unauthorized) — log in again"
                )
            try:
                payload = resp.json() if resp.content else {}
            except ValueError:
                payload = {}
            if resp.status_code >= 400:
                reason = _rejection_reason(payload) or f"HTTP {resp.status_code}"
                raise DhanOrderError(f"Dhan order call failed: {reason}")
            return payload
        raise DhanOrderError(f"Could not reach Dhan ({last_exc}) — order call NOT sent")

    def _map_order_to_broker_payload(self, order: BrokerOrder) -> dict[str, Any]:
        """Translate the generic :class:`BrokerOrder` into a Dhan v2 packet."""
        packet: dict[str, Any] = {
            "dhanClientId": self._require_client_id(),
            "transactionType": (order.side or "BUY").upper(),
            "exchangeSegment": self._map_exchange_segment(order),
            "productType": self._map_product(order.product),
            "orderType": self._map_order_type(order.order_type),
            "validity": "DAY",
            "securityId": self._security_id_for_order(order.symbol),
            "quantity": int(order.quantity),
            "disclosedQuantity": 0,
            "price": float(order.limit_price) if order.limit_price is not None else 0.0,
            "afterMarketOrder": False,
        }
        if order.client_order_id:
            packet["correlationId"] = str(order.client_order_id)[:25]
        return packet

    @staticmethod
    def _map_exchange_segment(order: BrokerOrder) -> str:
        """Dhan segment token — NSE equity by default (options come with F-13)."""
        exchange = (order.exchange or "NSE").upper()
        if exchange in ("NSE", "NSE_EQ"):
            return "NSE_EQ"
        if exchange in ("BSE", "BSE_EQ"):
            return "BSE_EQ"
        if exchange in ("NFO", "NSE_FNO"):
            return "NSE_FNO"
        raise DhanOrderError(f"unsupported exchange for Dhan orders: {exchange!r}")

    @staticmethod
    def _map_product(product: str | None) -> str:
        mapping = {
            None: "INTRADAY",
            "": "INTRADAY",
            "INTRADAY": "INTRADAY",
            "MIS": "INTRADAY",
            "DELIVERY": "CNC",
            "CNC": "CNC",
            "MARGIN": "MARGIN",
            "MTF": "MTF",
        }
        key = product.upper() if isinstance(product, str) else product
        if key not in mapping:
            raise DhanOrderError(f"unsupported product for Dhan orders: {product!r}")
        return mapping[key]

    @staticmethod
    def _map_order_type(order_type: str | None) -> str:
        mapping = {
            None: "MARKET",
            "": "MARKET",
            "MARKET": "MARKET",
            "LIMIT": "LIMIT",
            "STOP_LOSS": "STOP_LOSS",
            "SL": "STOP_LOSS",
            "STOP_LOSS_MARKET": "STOP_LOSS_MARKET",
            "SL-M": "STOP_LOSS_MARKET",
        }
        key = order_type.upper() if isinstance(order_type, str) else order_type
        if key not in mapping:
            raise DhanOrderError(f"unsupported order type for Dhan orders: {order_type!r}")
        return mapping[key]

    @staticmethod
    def _extract_order_id(payload: Any) -> str | None:
        if not isinstance(payload, dict):
            return None
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        for key in ("orderId", "order_id"):
            value = data.get(key)
            if value not in (None, ""):
                return str(value)
        return None

    @staticmethod
    def _extract_data_rows(payload: Any) -> list[dict[str, Any]]:
        """Pull the list of row dicts out of a Dhan v2 response envelope.

        Dhan wraps data in ``{"data": [...]}`` or returns a bare list.
        """
        if isinstance(payload, dict):
            data = payload.get("data")
            if isinstance(data, list):
                return [r for r in data if isinstance(r, dict)]
            return []
        if isinstance(payload, list):
            return [r for r in payload if isinstance(r, dict)]
        return []

    def _fetch_order_rows(self) -> list[dict]:
        """Raw Dhan v2 order-book rows (``GET /v2/orders``)."""
        payload = self._api_request("GET", _ORDERS_PATH)
        if isinstance(payload, dict):
            payload = payload.get("data")
        if payload is None:
            return []
        if not isinstance(payload, list):
            raise DhanOrderError("Dhan order book response was not a list of orders")
        return [row for row in payload if isinstance(row, dict)]

    def _order_from_row(self, row: dict[str, Any]) -> BrokerOrder:
        """Best-effort mapping of one Dhan order-book row to :class:`BrokerOrder`."""

        def _int(value: Any) -> int:
            try:
                return int(value)
            except (TypeError, ValueError):
                return 0

        def _float(value: Any) -> float | None:
            try:
                return float(value) if value not in (None, "") else None
            except (TypeError, ValueError):
                return None

        status = str(row.get("orderStatus") or row.get("status") or "OPEN").upper()
        order_id = row.get("orderId") or row.get("order_id")
        return BrokerOrder(
            broker_order_id=BrokerOrderId(str(order_id)) if order_id not in (None, "") else None,
            client_order_id=row.get("correlationId") or row.get("correlation_id"),
            symbol=str(row.get("tradingSymbol") or row.get("tradingsymbol") or ""),
            side=str(row.get("transactionType") or row.get("transaction_type") or "BUY").upper(),
            quantity=_int(row.get("quantity")),
            order_type=str(row.get("orderType") or row.get("order_type") or "MARKET").upper(),
            limit_price=_float(row.get("price")),
            status=status,
            filled_quantity=_int(row.get("filledQty") or row.get("filled_quantity")),
            average_fill_price=_float(row.get("averageTradedPrice") or row.get("average_price")),
            exchange=str(row.get("exchangeSegment") or "NSE_EQ"),
            product=row.get("productType") or row.get("product"),
            created_at=row.get("createTime") or row.get("created_at"),
            tag={"raw_status": status},
        )

    def _security_id_for_order(self, symbol: str) -> str:
        """Dhan securityId for ``symbol`` — env override first, scrip master second.

        * ``DHAN_SECURITY_IDS`` (JSON ``{"RELIANCE": "2885", ...}``) wins;
        * otherwise the public compact scrip master CSV is downloaded once
          per process and filtered to NSE equity rows;
        * unknown symbol → :class:`DhanOrderError` (fail-closed — an order
          for an unmapped instrument must never guess an id).
        """
        key = (symbol or "").strip().upper()
        if not key:
            raise DhanOrderError("order symbol is empty — cannot resolve a Dhan security id")
        if key in self._order_security_ids:
            return self._order_security_ids[key]

        raw = os.getenv("DHAN_SECURITY_IDS", "").strip()
        if raw:
            try:
                overrides = json.loads(raw)
                if isinstance(overrides, dict):
                    self._order_security_ids.update(
                        {str(k).upper(): str(v) for k, v in overrides.items()}
                    )
            except json.JSONDecodeError:
                logger.warning("DHAN_SECURITY_IDS is not valid JSON — ignored")
        if key in self._order_security_ids:
            return self._order_security_ids[key]

        self._order_security_ids.update(_load_scrip_master(self._http_timeout))
        if key not in self._order_security_ids:
            raise DhanOrderError(
                f"no Dhan security id for {key!r} — not in the scrip master; "
                "set DHAN_SECURITY_IDS in .env to map it explicitly"
            )
        return self._order_security_ids[key]

    @staticmethod
    def _api_base_url() -> str:
        return os.getenv("DHAN_API_BASE_URL", _API_BASE_URL).rstrip("/")

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _login_failure(self, message: str) -> dict[str, Any]:
        """Record a failed login: no temp context may survive a rejection."""
        self._temp_auth_context = None
        return {"success": False, "message": message, "requires_totp": False}

    def _generate_token(self, client_id: str, pin: str, totp: str) -> dict[str, Any]:
        """One ``generateAccessToken`` call (single retry on transient errors).

        Raises :class:`DhanAuthError` with a user-facing message when the
        request is rejected (HTTP 401/403, error payload, non-success).
        """
        url = f"{self._auth_base_url()}{_GENERATE_TOKEN_PATH}"
        params = {
            "dhanClientId": client_id,
            "pin": pin,
            "totp": totp,
        }
        last_exc: Exception | None = None
        for attempt in range(self._retries + 1):
            try:
                resp = requests.post(url, params=params, timeout=self._http_timeout)
                break
            except requests.RequestException as exc:
                last_exc = exc
                if attempt < self._retries:
                    time.sleep(1.0)
        else:
            raise DhanAuthError(
                "Could not reach Dhan — check your connection and try again"
            ) from last_exc

        try:
            payload: Any = resp.json()
        except ValueError:
            payload = None

        if not resp.ok:
            default = (
                "Invalid Dhan client ID, PIN, or TOTP"
                if resp.status_code in (401, 403)
                else f"Dhan request failed (HTTP {resp.status_code})"
            )
            raise DhanAuthError(_rejection_reason(payload) or default)
        reason = _rejection_reason(payload)
        if reason:
            raise DhanAuthError(reason)
        return payload if isinstance(payload, dict) else {}

    @staticmethod
    def _extract_token(payload: dict[str, Any]) -> str | None:
        """Pull the access token out of either known response shape."""
        token = (
            payload.get("accessToken")
            or payload.get("access_token")
            or (payload.get("data") or {}).get("accessToken")
        )
        if isinstance(token, str) and token.strip():
            return token.strip()
        return None

    def _compute_expiry(self, payload: dict[str, Any]) -> datetime:
        """Prefer a server-provided expiry; fall back to the configured TTL."""
        raw = (
            payload.get("expiryTime")
            or payload.get("expiry_time")
            or payload.get("expires_at")
        )
        if isinstance(raw, str) and raw.strip():
            try:
                dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
                if dt.tzinfo is not None:
                    # Session comparisons are naive-local everywhere (same
                    # convention as MStockBroker._now); normalize to local.
                    dt = dt.astimezone().replace(tzinfo=None)
                return dt
            except ValueError:
                logger.warning("Dhan returned unparseable expiryTime %r — using TTL", raw)
        expires_in = payload.get("expires_in")
        if isinstance(expires_in, (int, float)) and expires_in > 0:
            return self._now() + timedelta(seconds=int(expires_in))
        return self._now() + self._session_ttl

    @staticmethod
    def _auth_base_url() -> str:
        return os.getenv("DHAN_AUTH_BASE_URL", _AUTH_BASE_URL).rstrip("/")

    @staticmethod
    def _api_key_available() -> bool:
        """True when a Dhan data API key is configured in the environment."""
        return bool(os.getenv("DHAN_API_KEY", "").strip())

    @staticmethod
    def _now() -> datetime:
        return datetime.now()

    # ------------------------------------------------------------------
    # WebSocket market depth feed (shadow / corroboration use)
    # ------------------------------------------------------------------

    def _init_websocket_feed(self) -> None:
        """Attach the Dhan depth wrapper once a session token exists.

        The socket stays cold until the first ``subscribe_tokens_ws`` — an
        attached-but-idle feed costs nothing.  Re-login replaces the wrapper:
        the subscription registry resets with the socket generation, and
        tick listeners are re-attached.
        """
        try:
            from backtest.data.dhan_ws_wrapper import DhanWebSocketWrapper

            if self._ws_feed is not None:
                close_old = getattr(self._ws_feed, "close", None)
                if callable(close_old):
                    close_old()
            with self._ws_lock:
                tick_listeners = list(self._ws_tick_listeners)
                self._ws_subscribed_tokens = set()
                self._ws_token_modes = {}
                self._ws_started = False

            logger.info("Attaching Dhan WebSocket depth feed")
            self._ws_feed = DhanWebSocketWrapper(
                token_provider=lambda: self._access_token or "",
                client_id_provider=lambda: self._client_id or "",
            )
            for tick_cb in tick_listeners:
                try:
                    self._ws_feed.add_tick_listener(tick_cb)
                except Exception:  # noqa: BLE001
                    logger.debug("Could not re-attach WS tick listener", exc_info=True)

            with self._ws_lock:
                reinit_cbs = list(self._ws_reinit_listeners)
            for cb in reinit_cbs:
                try:
                    cb()
                except Exception:  # noqa: BLE001
                    logger.debug("WS reinit listener failed", exc_info=True)

        except Exception as exc:  # noqa: BLE001 — HTTP fallback stays
            logger.error("Failed to attach Dhan WebSocket feed: %s", exc)
            self._ws_feed = None

    def _teardown_websocket_feed(self) -> None:
        """Close and forget the WS feed (logout / session expiry)."""
        with self._ws_lock:
            feed = self._ws_feed
            self._ws_feed = None
            self._ws_subscribed_tokens = set()
            self._ws_token_modes = {}
            self._ws_started = False
        if feed is not None:
            close_fn = getattr(feed, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:  # noqa: BLE001
                    logger.debug("Dhan WS close() raised", exc_info=True)

    def ws_subscribed_tokens(self) -> set[str]:
        """Snapshot copy of the instrument keys the socket believes it holds."""
        with self._ws_lock:
            return set(self._ws_subscribed_tokens)

    def add_ws_reinit_listener(self, callback: Callable[[], None]) -> None:
        """Register a callback fired whenever re-login creates a new WS feed."""
        if not callable(callback):
            raise TypeError("ws reinit listener must be callable")
        with self._ws_lock:
            if callback not in self._ws_reinit_listeners:
                self._ws_reinit_listeners.append(callback)

    def remove_ws_reinit_listener(self, callback: Callable[[], None]) -> None:
        with self._ws_lock:
            if callback in self._ws_reinit_listeners:
                self._ws_reinit_listeners.remove(callback)

    def add_tick_listener(self, callback: Callable[[dict[str, dict]], None]) -> None:
        """Register a coalesced WS tick listener preserved across re-login."""
        if not callable(callback):
            raise TypeError("tick listener must be callable")
        with self._ws_lock:
            if callback not in self._ws_tick_listeners:
                self._ws_tick_listeners.append(callback)
            feed = self._ws_feed
        if feed is not None:
            add_fn = getattr(feed, "add_tick_listener", None)
            if callable(add_fn):
                add_fn(callback)

    def remove_tick_listener(self, callback: Callable[[dict[str, dict]], None]) -> None:
        with self._ws_lock:
            if callback in self._ws_tick_listeners:
                self._ws_tick_listeners.remove(callback)
            feed = self._ws_feed
        if feed is not None:
            remove_fn = getattr(feed, "remove_tick_listener", None)
            if callable(remove_fn):
                remove_fn(callback)

    def subscribe_tokens_ws(
        self,
        instrument_keys: Iterable[Any],
        mode: str = "full",
        *,
        wait_timeout: float = 0.0,
    ) -> list[str]:
        """Batch-subscribe instrument keys on the Dhan depth feed.

        Keys are ``"segment:securityId"`` strings (e.g.
        ``"NSE_EQ:12345"``).  Non-blocking by default.  The first call
        opens the socket (``start``); later calls send ``sub`` frames.
        """
        parsed: list[str] = []
        seen: set[str] = set()
        for raw_key in instrument_keys:
            key = str(raw_key).strip()
            if key and key not in seen:
                seen.add(key)
                parsed.append(key)
        if not parsed:
            return []

        with self._ws_lock:
            for key in parsed:
                self._ws_token_modes[key] = mode
            feed = self._ws_feed
            if feed is None:
                return []
            to_send = [k for k in parsed if k not in self._ws_subscribed_tokens]
            started = self._ws_started

        if not to_send and started:
            return []

        if not started:
            start_fn = getattr(feed, "start", None)
            if callable(start_fn):
                try:
                    start_fn(to_send or parsed, mode)
                except Exception as exc:  # noqa: BLE001
                    logger.error("Dhan WS start failed for %s: %s", parsed[:10], exc)
                    return []
                with self._ws_lock:
                    self._ws_started = True
                    for key in (to_send or parsed):
                        self._ws_subscribed_tokens.add(key)
                logger.info(
                    "Dhan WS socket starting with %d key(s) (mode=%s): %s",
                    len(to_send or parsed), mode, (to_send or parsed)[:10],
                )
                return to_send or parsed

        if to_send:
            sub_fn = getattr(feed, "subscribe", None)
            if callable(sub_fn):
                try:
                    sub_fn(to_send, mode)
                except Exception as exc:  # noqa: BLE001
                    logger.error("Dhan WS subscribe failed for %s: %s", to_send[:10], exc)
                    return []
                with self._ws_lock:
                    for key in to_send:
                        self._ws_subscribed_tokens.add(key)
                logger.info("Dhan WS subscribed %d new key(s): %s", len(to_send), to_send[:10])
        return to_send

    def unsubscribe_tokens_ws(self, instrument_keys: Iterable[Any]) -> list[str]:
        """Batch-unsubscribe instrument keys from the Dhan depth feed."""
        parsed = [str(k).strip() for k in instrument_keys if str(k).strip()]
        if not parsed:
            return []
        with self._ws_lock:
            feed = self._ws_feed
            if feed is None:
                return []
        unsub_fn = getattr(feed, "unsubscribe", None)
        if callable(unsub_fn):
            try:
                unsub_fn(parsed)
            except Exception as exc:  # noqa: BLE001
                logger.error("Dhan WS unsubscribe failed for %s: %s", parsed[:10], exc)
                return []
        with self._ws_lock:
            for key in parsed:
                self._ws_subscribed_tokens.discard(key)
                self._ws_token_modes.pop(key, None)
        return parsed

    def get_ws_quote(
        self, instrument_key: str, max_age_seconds: float = 10.0
    ) -> dict[str, Any]:
        """Latest cached L1/depth row for ``instrument_key`` from the WS feed.

        Returns an empty dict when there is no feed, the key is not
        subscribed, or the cached row is older than ``max_age_seconds``.
        """
        if not self._ws_feed:
            return {}
        key = str(instrument_key)
        with self._ws_lock:
            if key not in self._ws_subscribed_tokens:
                return {}
        getter = getattr(self._ws_feed, "get_quote", None)
        if not callable(getter):
            return {}
        try:
            row = getter(key)
        except Exception:  # noqa: BLE001
            logger.debug("Dhan WS quote read failed for %s", key, exc_info=True)
            return {}
        if not isinstance(row, dict):
            return {}
        mono = row.get("recv_mono")
        if isinstance(mono, (int, float)):
            if time.monotonic() - float(mono) > max_age_seconds:
                return {}
        return row
