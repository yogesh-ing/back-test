"""DhanHQ v2 Market Feed — real-time depth over WebSocket (binary struct frames).

Mirror of :mod:`backtest.data.upstox_ws_wrapper` for the Dhan venue, built
from the vendor SDK:

    reference-code/DhanHQ-py-main/src/dhanhq/marketfeed.py

Dhan v2 socket: ``wss://api-feed.dhan.co?version=2&token={access_token}
&clientId={client_id}&authType=2`` — the access token travels in the URL, so
there is no separate authorize HTTP call (unlike Upstox V3).

Subscription frames are JSON text::

    {"RequestCode": 15, "InstrumentCount": N,
     "InstrumentList": [{"ExchangeSegment": "...", "SecurityId": "..."}]}

RequestCode: Ticker=15, Quote=17, Depth=19, Full=21 (v2 allows 15/17/21).
Unsubscribe = RequestCode + 1. Instruments are sent in batches of 100.

Responses are binary; the first byte is the frame type:
    2=ticker, 3=market depth, 4=quote, 5=oi, 6=prev_close, 7=status, 8=full, 50=server disconnect

The public surface intentionally matches UpstoxWebSocketWrapper so one harness
can consume either feed
(ltp/bid/ask/volume/oi/ohlc/depth/timestamp/recv_mono/recv_utc/source/mode/
ladder_status/ltp_mono).

CLOCK
-----
Arrival instants are aware UTC via ``iso_utc(now_utc())``. Dhan's LTT/LTQ
stamps are epoch seconds (market clock, UTC) and enter through
``from_market_clock()``. No ``utcnow()``, no bare ``now()``.

SECRETS
-------
The access token is embedded in the socket URI — it *is* a credential. It is
never logged, printed or written; only a redacted URL reaches a log.
"""

from __future__ import annotations

import json
import logging
import os
import struct
import threading
import time
from typing import Any, Callable, Dict, List, Optional

import websocket

from backtest.timekeeping import from_market_clock, iso_utc, now_utc

try:
    from backtest.data.feed_depth_recorder import record_depth_packet
except Exception:  # pragma: no cover - observability is optional
    record_depth_packet = None  # type: ignore[assignment]

logger = logging.getLogger("backtest.data.dhan_ws_wrapper")

__all__ = ["DhanWebSocketWrapper", "DhanFeedError", "DhanSubscriptionLimitError"]

#: Dhan v2 market-feed socket (marketfeed.py:20). Overridable for sandboxing.
WS_URL = "wss://api-feed.dhan.co"

#: Request codes (marketfeed.py:33-36).
REQUEST_TICKER = 15
REQUEST_QUOTE = 17
REQUEST_DEPTH = 19
REQUEST_FULL = 21

#: Unsubscribe = request code + 1 (marketfeed.py unsubscribe_symbols).
_UNSUB_OFFSET = 1

#: Modes map to request codes.
MODE_TICKER = "ticker"
MODE_QUOTE = "quote"
MODE_FULL = "full"
VALID_MODES = (MODE_TICKER, MODE_QUOTE, MODE_FULL)
MODE_REQUEST_CODE = {
    MODE_TICKER: REQUEST_TICKER,
    MODE_QUOTE: REQUEST_QUOTE,
    MODE_FULL: REQUEST_FULL,
}

#: Exchange segment codes (marketfeed.py:23-30).
SEGMENT_IDX = "IDX_I"
SEGMENT_NSE_EQ = "NSE_EQ"
SEGMENT_NSE_FNO = "NSE_FNO"
SEGMENT_NSE_CURR = "NSE_CURRENCY"
SEGMENT_BSE_EQ = "BSE_EQ"
SEGMENT_MCX = "MCX_COMM"
SEGMENT_BSE_CURR = "BSE_CURRENCY"
SEGMENT_BSE_FNO = "BSE_FNO"
_SEGMENT_BY_CODE = {
    0: SEGMENT_IDX,
    1: SEGMENT_NSE_EQ,
    2: SEGMENT_NSE_FNO,
    3: SEGMENT_NSE_CURR,
    4: SEGMENT_BSE_EQ,
    5: SEGMENT_MCX,
    7: SEGMENT_BSE_CURR,
    8: SEGMENT_BSE_FNO,
}

#: Per-mode key ceiling per socket (Dhan SDK batches at 100; this is a guard).
MODE_KEY_LIMITS = {MODE_TICKER: 3000, MODE_QUOTE: 3000, MODE_FULL: 2000}

#: SDK batches instruments in groups of 100 per subscription frame.
_BATCH_SIZE = 100

_DEFAULT_RECONNECT_DELAY_S = 2.0
_DEFAULT_MAX_RECONNECTS = 20


class DhanFeedError(RuntimeError):
    """The feed could not be authorised or the socket failed unrecoverably."""


class DhanSubscriptionLimitError(ValueError):
    """More instrument keys requested than the per-socket ceiling."""


def _utc_iso() -> str:
    """Arrival stamp for a frame: aware UTC, offset stated (timekeeping contract)."""
    return iso_utc(now_utc())


def _money(value: Any) -> Optional[float]:
    """Round a wire price to 2 decimals.

    Dhan sends prices as float32 (the SDK prints them with ``{:.2f}``), so a
    raw float32 value like 2499.449951171875 must be snapped to 2499.45 before
    it reaches a ladder or a quote row.
    """
    if value is None or value == 0:
        return None
    return round(float(value), 2)


class DhanWebSocketWrapper:
    """Latest sanitized quote/depth per instrument key, fed by one WebSocket.

    Parameters
    ----------
    access_token:
        Dhan access token (placed in the socket URL). Pass ``None`` with
        ``token_provider`` when the token must be re-resolved on every
        (re)connect.
    client_id:
        Dhan client id (placed in the socket URL). Pass ``None`` with
        ``client_id_provider`` when it must be re-resolved.
    token_provider / client_id_provider:
        Callables used instead of the static values when set.
    mode:
        Subscription mode; ``full`` gives LTP + 5-level depth (+ quote fields).
    ws_url / reconnect_delay_s / max_reconnects:
        Wire overrides, mostly for tests.
    """

    #: Ladder quality labels — the same vocabulary Upstox's wrapper publishes.
    LADDER_OK = "ok"
    LADDER_BLANK = "blank"
    LADDER_NONE = "none"
    LADDER_ONE_SIDED = "one_sided"
    LADDER_CROSSED = "crossed"
    LADDER_UNSORTED = "unsorted"

    def __init__(
        self,
        access_token: Optional[str] = None,
        client_id: Optional[str] = None,
        *,
        token_provider: Optional[Callable[[], str]] = None,
        client_id_provider: Optional[Callable[[], str]] = None,
        mode: str = MODE_FULL,
        ws_url: Optional[str] = None,
        reconnect_delay_s: float = _DEFAULT_RECONNECT_DELAY_S,
        max_reconnects: int = _DEFAULT_MAX_RECONNECTS,
        request_timeout_s: float = 15.0,
        coalesce_ms: float = 150.0,
    ) -> None:
        if mode not in VALID_MODES:
            raise ValueError(f"mode must be one of {VALID_MODES}, got {mode!r}")
        self._token = str(access_token or "")
        self._client_id = str(client_id or os.getenv("DHAN_CLIENT_ID") or "")
        self._token_provider = token_provider
        self._client_id_provider = client_id_provider
        self.mode = mode
        self.ws_url = str(
            ws_url or os.getenv("DHAN_WS_URL") or WS_URL
        )
        self._reconnect_delay_s = float(reconnect_delay_s)
        self._max_reconnects = int(max_reconnects)
        self._request_timeout_s = float(request_timeout_s)

        self._quotes: Dict[str, dict] = {}
        self._frames: Dict[str, int] = {}
        self._blank_ladder_counts: Dict[str, int] = {}
        self._last_status_logged: Dict[str, str] = {}
        self._raw_types: Dict[str, int] = {}
        self._lock = threading.Lock()
        self._connected = threading.Event()
        self._stop = threading.Event()
        self._last_any_tick_mono: float = 0.0
        self._keys: List[str] = []  # "segment:securityId"
        self._app: Optional[Any] = None
        self._thread: Optional[threading.Thread] = None

        #: Coalesced tick bus (the upstox/mstock twin): listeners get
        #: ``{instrument_key: row}`` batches at most every ``coalesce_ms``.
        self._coalesce_s: float = max(0.0, float(coalesce_ms) / 1000.0)
        self._listeners: List[Callable[[Dict[str, dict]], None]] = []
        self._dirty_tokens: set = set()
        self._dirty_event = threading.Event()
        self._dispatcher_thread: Optional[threading.Thread] = None

        #: Public observability — what the socket actually did.
        self.closes: List[tuple] = []
        self.errors: List[str] = []
        self.authorizations = 0
        self.segment_status: Dict[str, str] = {}
        self.last_ws_url: str = ""
        self.last_error: Optional[str] = None

    # -- credentials ---------------------------------------------------------

    def _credentials(self) -> tuple[str, str]:
        """``(access_token, client_id)`` resolved per connection attempt."""
        if self._token_provider is not None:
            token = str(self._token_provider() or "")
        else:
            token = self._token
        if self._client_id_provider is not None:
            client_id = str(self._client_id_provider() or "")
        else:
            client_id = self._client_id
        if not token:
            raise DhanFeedError("no Dhan access token — borrow or log in first")
        if not client_id:
            raise DhanFeedError("no Dhan client id — borrow or log in first")
        return token, client_id

    def _socket_url(self) -> str:
        token, client_id = self._credentials()
        return (
            f"{self.ws_url}?version=2&token={token}&clientId={client_id}&authType=2"
        )

    # -- lifecycle -----------------------------------------------------------

    def start(self, instrument_keys: List[str], mode: Optional[str] = None) -> None:
        """Connect and subscribe ``instrument_keys`` in a background thread.

        ``instrument_keys`` are ``"segment:securityId"`` strings (e.g.
        ``"NSE_EQ:2885"``, ``"IDX_I:11957"``).
        """
        keys = [str(k).strip() for k in instrument_keys if str(k).strip()]
        if not keys:
            raise ValueError("no instrument keys to subscribe")
        self.check_limits(keys, mode or self.mode)
        self._keys = keys
        self.mode = mode or self.mode
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._session_loop, name="dhan-ws-feed", daemon=True
        )
        self._thread.start()

    def check_limits(self, keys: List[str], mode: str) -> None:
        """Refuse a subscription the per-socket ceiling would drop."""
        limit = MODE_KEY_LIMITS.get(mode)
        if limit is None:
            return
        with self._lock:
            already = set(self._keys)
        joint = already | {str(k).strip() for k in keys if str(k).strip()}
        if len(joint) > limit:
            raise DhanSubscriptionLimitError(
                f"mode {mode!r} allows {limit} instrument keys per socket; "
                f"this socket already carries {len(already)} keys and "
                f"{len(keys)} more were asked — {len(joint)} unique together"
            )

    def wait_for_connection(self, timeout: float = 15.0) -> bool:
        """True once the socket is up. Frames still may take a moment."""
        return self._connected.wait(timeout=timeout)

    def is_connected(self) -> bool:
        return self._connected.is_set()

    def last_any_tick_mono(self) -> float:
        """Monotonic arrival of the newest frame across any subscribed key."""
        with self._lock:
            return self._last_any_tick_mono

    def close(self) -> None:
        """Stop the reader thread and close the socket. Idempotent."""
        self._stop.set()
        self._dirty_event.set()
        self._connected.clear()
        app = self._app
        if app is not None:
            try:
                app.close()
            except Exception:  # noqa: BLE001 - shutdown best effort
                logger.debug("dhan ws: close() raised", exc_info=True)
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3.0)
        dispatcher = self._dispatcher_thread
        if dispatcher is not None and dispatcher is not threading.current_thread():
            dispatcher.join(timeout=3.0)

    def __enter__(self) -> "DhanWebSocketWrapper":
        return self

    def __exit__(self, *exc: Any) -> bool:
        self.close()
        return False

    # -- session loop --------------------------------------------------------

    def _session_loop(self) -> None:
        """Connect, stream, and reconnect on every close."""
        attempt = 0
        while not self._stop.is_set():
            try:
                url = self._socket_url()
            except DhanFeedError as exc:
                self.last_error = str(exc)
                self.errors.append(f"credentials: {exc}")
                logger.error("dhan ws credentials missing: %s", exc)
                return

            self.authorizations += 1
            self.last_ws_url = url  # redacted only at log time
            app = websocket.WebSocketApp(
                url,
                on_open=self._on_open,
                on_message=self._on_message,
                on_error=self._on_error,
                on_close=self._on_close,
            )
            self._app = app
            try:
                app.run_forever(skip_utf8_validation=True)
            except Exception as exc:  # noqa: BLE001 - the loop must survive
                self.last_error = f"{type(exc).__name__}: {exc}"
                self.errors.append(self.last_error)
                logger.warning("dhan ws run_forever raised: %s", self.last_error)
            self._app = None
            self._connected.clear()
            if self._stop.is_set():
                return
            attempt += 1
            if attempt > self._max_reconnects:
                logger.error("dhan ws: reconnect ceiling (%s) reached", self._max_reconnects)
                return
            if self._stop.wait(self._reconnect_delay_s):
                return
            logger.info("dhan ws reconnecting (attempt %s, socket closed)", attempt)

    # -- websocket callbacks -------------------------------------------------

    def forget_token(self, instrument_key: str) -> bool:
        """Drop every cached trace of a key (unsubscribe / re-login)."""
        key = str(instrument_key)
        with self._lock:
            existed = self._quotes.pop(key, None) is not None
            self._blank_ladder_counts.pop(key, None)
            self._last_status_logged.pop(key, None)
            self._dirty_tokens.discard(key)
        return existed

    def _purge_all(self) -> None:
        """Start a cache generation: no row may outlive the socket that wrote it."""
        with self._lock:
            self._quotes.clear()
            self._blank_ladder_counts.clear()
            self._last_status_logged.clear()
            self._dirty_tokens.clear()
            self._last_any_tick_mono = 0.0

    # -- coalesced tick bus --------------------------------------------------

    def add_tick_listener(self, callback: Callable[[Dict[str, dict]], None]) -> None:
        """Register a listener receiving coalesced ``{instrument_key: row}`` batches."""
        if not callable(callback):
            raise TypeError("tick listener must be callable")
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)
            self._ensure_dispatcher_locked()

    def remove_tick_listener(self, callback: Callable[[Dict[str, dict]], None]) -> None:
        """Unregister a previously registered tick listener."""
        with self._lock:
            if callback in self._listeners:
                self._listeners.remove(callback)

    register_listener = add_tick_listener
    unregister_listener = remove_tick_listener

    def _ensure_dispatcher_locked(self) -> None:
        if self._stop.is_set():
            return
        if self._dispatcher_thread is not None and self._dispatcher_thread.is_alive():
            return
        self._dispatcher_thread = threading.Thread(
            target=self._dispatch_loop, name="dhan-tick-bus", daemon=True
        )
        self._dispatcher_thread.start()

    def _dispatch_loop(self) -> None:
        while not self._stop.is_set():
            self._dirty_event.wait()
            if self._stop.is_set():
                break
            if self._coalesce_s > 0.0:
                if self._stop.wait(timeout=self._coalesce_s):
                    break

            with self._lock:
                self._dirty_event.clear()
                if not self._dirty_tokens or not self._listeners:
                    self._dirty_tokens.clear()
                    continue
                tokens = list(self._dirty_tokens)
                self._dirty_tokens.clear()
                batch: Dict[str, dict] = {
                    tok: dict(self._quotes[tok])
                    for tok in tokens
                    if tok in self._quotes
                }
                listeners = list(self._listeners)

            if not batch:
                continue

            for listener in listeners:
                try:
                    listener(batch)
                except Exception:  # noqa: BLE001 — never crash bus or reader
                    logger.exception("dhan tick bus listener error")

    def _on_open(self, ws: Any) -> None:
        """Subscribe on every (re)connect; the socket starts with no subscriptions."""
        self._purge_all()
        self._connected.set()
        self.last_error = None
        logger.info("dhan ws connected via %s", self._redact_ws_url(self.last_ws_url))
        try:
            self.send(ws, self._keys, self._request_code_for(self.mode))
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"subscribe: {exc}"
            logger.error("dhan ws subscribe failed: %s", exc)

    def _on_message(self, ws: Any, message: Any) -> None:
        """Decode one binary frame into cached rows."""
        recv_mono = time.monotonic()
        recv_utc = _utc_iso()
        if isinstance(message, str):
            self.errors.append(f"unexpected text frame: {message[:160]}")
            logger.warning("dhan ws: text frame ignored (%s)", message[:120])
            return
        try:
            rows = self._ingest(message, recv_mono=recv_mono, recv_utc=recv_utc)
        except Exception as exc:  # noqa: BLE001 - a bad frame must not kill the reader
            self.errors.append(f"frame decode: {type(exc).__name__}: {exc}")
            logger.warning("dhan ws: undecodable frame (%s bytes): %s", len(message), exc)
            return
        for key, row in rows.items():
            try:
                record_depth_packet("dhan", row, token=key)
            except Exception:  # noqa: BLE001 - observability must never kill the reader
                logger.debug("dhan ws: depth recorder dropped a row for %s", key)

    def _on_error(self, ws: Any, error: Any) -> None:
        text = f"{type(error).__name__}: {error}"
        self.errors.append(text[:300])
        self.last_error = text[:300]
        logger.warning("dhan ws socket error: %s", text[:200])

    def _on_close(self, ws: Any, code: Any, reason: Any) -> None:
        self._connected.clear()
        self.closes.append((code, reason))
        if not self._stop.is_set():
            logger.info("dhan ws closed code=%s reason=%s — will reconnect", code, reason)

    # -- wire frames ---------------------------------------------------------

    @staticmethod
    def _redact_ws_url(url: str) -> str:
        """Strip the credential query params from a socket URI before display."""
        import re as _re

        return _re.sub(
            r"([?&](?:token|clientId|authType)=)[^&]*", r"\1<redacted>", str(url)
        )

    def build_subscription_message(
        self, keys: List[str], request_code: int
    ) -> Dict[str, Any]:
        """Build one Dhan v2 subscription payload (JSON, sent as a text frame).

        ``keys`` are ``"segment:securityId"``; the message carries
        ``ExchangeSegment`` and ``SecurityId`` separately per the SDK.
        """
        instruments: List[Dict[str, str]] = []
        for key in keys:
            segment, _, security_id = str(key).partition(":")
            instruments.append(
                {"ExchangeSegment": segment.upper(), "SecurityId": security_id}
            )
        batches = [
            instruments[i : i + _BATCH_SIZE]
            for i in range(0, len(instruments), _BATCH_SIZE)
        ]
        return {
            "RequestCode": request_code,
            "InstrumentCount": len(instruments),
            "InstrumentList": instruments,
            "_batches": batches,
        }

    def send(self, ws: Any, keys: List[str], request_code: int) -> None:
        """Send subscription frames for ``keys`` (one text frame per batch)."""
        payload = self.build_subscription_message(keys, request_code)
        for batch in payload["_batches"]:
            frame = {
                "RequestCode": request_code,
                "InstrumentCount": len(batch),
                "InstrumentList": batch,
            }
            ws.send(json.dumps(frame))
        mode = next(
            (name for name, code in MODE_REQUEST_CODE.items() if code == request_code),
            self.mode,
        )
        logger.info(
            "dhan ws sent subscribe for %s keys mode=%s", len(keys), mode
        )

    def _request_code_for(self, mode: Optional[str]) -> int:
        request_code = MODE_REQUEST_CODE.get(mode or self.mode or MODE_FULL)
        if request_code is None:
            raise ValueError(f"unknown mode {mode!r}")
        return request_code

    def subscribe(self, keys: List[str], mode: Optional[str] = None) -> None:
        """Add keys mid-session."""
        self._mutate_keys("sub", keys, mode)

    def change_mode(self, keys: List[str], mode: str) -> None:
        """Switch mode for already-subscribed keys (re-subscribe in new mode)."""
        self._mutate_keys("sub", keys, mode)

    def unsubscribe(self, keys: List[str]) -> None:
        """Stop updates for keys and purge their cache (code + 1 per SDK)."""
        self._mutate_keys("unsub", keys)
        with self._lock:
            for key in keys:
                key = str(key)
                self._quotes.pop(key, None)
                self._frames.pop(key, None)
                self._blank_ladder_counts.pop(key, None)
                self._last_status_logged.pop(key, None)

    def _mutate_keys(self, method: str, keys: List[str], mode: Optional[str] = None) -> None:
        keys = [str(k).strip() for k in keys if str(k).strip()]
        if not keys:
            raise ValueError("no instrument keys given")
        app = self._app
        if app is None:
            raise DhanFeedError("socket is not connected — call start() first")
        if method == "unsub":
            request_code = self._request_code_for(None) + _UNSUB_OFFSET
        else:
            request_code = self._request_code_for(mode)
        with self._lock:
            for key in keys:
                if method != "sub" and key not in self._keys:
                    raise ValueError(f"{key} is not subscribed")
            if method == "sub":
                for key in keys:
                    if key not in self._keys:
                        self._keys.append(key)
            elif method == "unsub":
                self._keys = [k for k in self._keys if k not in keys]
        self.send(app, keys, request_code)
        logger.info("dhan ws sent %s for %s keys", method, len(keys))

    def ws_subscribed_tokens(self) -> List[str]:
        """Keys currently subscribed on this socket (a copy)."""
        with self._lock:
            return list(self._keys)

    def get_quote(self, instrument_key: str) -> Optional[dict]:
        """Latest cached row for ``instrument_key`` ("segment:securityId")."""
        key = str(instrument_key)
        with self._lock:
            row = self._quotes.get(key)
        return dict(row) if row is not None else None

    # -- decode + sanitize ---------------------------------------------------

    def _ingest(
        self,
        message: bytes,
        *,
        recv_mono: Optional[float] = None,
        recv_utc: Optional[str] = None,
    ) -> Dict[str, dict]:
        """Fold one binary frame into the cache. Returns the new rows."""
        mono = time.monotonic() if recv_mono is None else float(recv_mono)
        utc = _utc_iso() if recv_utc is None else str(recv_utc)
        if not message:
            return {}
        frame_type = message[0]
        with self._lock:
            type_name = f"type_{frame_type}"
            self._raw_types[type_name] = self._raw_types.get(type_name, 0) + 1

        rows: Dict[str, dict] = {}
        try:
            if frame_type == 2:
                rows = self._parse_ticker(message, mono, utc)
            elif frame_type == 3:
                rows = self._parse_depth(message, mono, utc)
            elif frame_type == 4:
                rows = self._parse_quote(message, mono, utc)
            elif frame_type == 5:
                rows = self._parse_oi(message, mono, utc)
            elif frame_type == 6:
                rows = self._parse_prev_close(message, mono, utc)
            elif frame_type == 7:
                self._parse_status(message)
            elif frame_type == 8:
                rows = self._parse_full(message, mono, utc)
            elif frame_type == 50:
                self._parse_server_disconnect(message)
            else:
                logger.warning("dhan ws: unknown frame type %s", frame_type)
        except Exception as exc:  # noqa: BLE001
            logger.warning("dhan ws: frame type %s decode failed: %s", frame_type, exc)
            return {}

        with self._lock:
            for key, row in rows.items():
                self._frames[key] = self._frames.get(key, 0) + 1
                retained = self._retain_ladder(key, row)
                self._quotes[key] = retained
                self._last_any_tick_mono = mono
                self._dirty_tokens.add(key)
                self._dirty_event.set()
        return {k: dict(self._quotes.get(k, row)) for k, row in rows.items()}

    def _key_for(self, exchange_segment: Any, security_id: Any) -> str:
        if isinstance(exchange_segment, str):
            seg = exchange_segment.strip().upper()
        else:
            seg = _SEGMENT_BY_CODE.get(int(exchange_segment), str(exchange_segment)).upper()
        sid = str(security_id).strip()
        return f"{seg}:{sid}"

    def _segment_status(self, segment: int, value: int) -> None:
        self.segment_status[str(_SEGMENT_BY_CODE.get(segment, segment))] = str(int(value))

    def _parse_status(self, message: bytes) -> None:
        # <BHBI: type, ?, exchange_segment(B), status(I)
        try:
            unpacked = struct.unpack("<BHBI", message[:8])
            self._segment_status(unpacked[2], unpacked[3])
        except struct.error:
            pass
        logger.info("dhan ws market status: %s", self.segment_status)

    def _parse_server_disconnect(self, message: bytes) -> None:
        try:
            unpacked = struct.unpack("<BHBIH", message[:10])
            code = unpacked[4]
        except struct.error:
            code = -1
        reasons = {
            805: "active websocket connections exceeded",
            806: "subscribe to Data APIs to continue",
            807: "access token expired",
            808: "invalid client id",
            809: "authentication failed",
        }
        self.last_error = f"server disconnect code={code}: {reasons.get(code, 'unknown')}"
        logger.error("dhan ws server disconnection: %s", self.last_error)

    def _parse_ticker(self, message: bytes, mono: float, utc: str) -> Dict[str, dict]:
        # <BHBIfI: type, H, segment(B), security_id(I), LTP(f), LTT(I)
        try:
            _, _, segment, security_id, ltp, ltt = struct.unpack("<BHBIfI", message[:16])
        except struct.error:
            return {}
        key = self._key_for(segment, security_id)
        row = {
            "instrument_key": key,
            "ltp": _money(ltp),
            "bid": None,
            "ask": None,
            "spread": None,
            "volume": None,
            "oi": None,
            "ohlc": {},
            "depth": {"bid": [], "ask": []},
            "depth_levels": 0,
            "greeks": None,
            "timestamp": from_market_clock(float(ltt)) if ltt else None,
            "recv_mono": mono,
            "recv_utc": utc,
            "source": "ws",
            "feed_union": "ticker",
            "mode": self.mode,
            "ladder_status": self.LADDER_NONE,
            "depth_expected": False,
            "ltp_mono": mono,
            "last_trade_ts": from_market_clock(float(ltt)) if ltt else None,
            "close_price": None,
        }
        return {key: row}

    def _parse_quote(self, message: bytes, mono: float, utc: str) -> Dict[str, dict]:
        # <BHBIfHIfIIIffff: ... security_id(I), LTP(f), LTQ(H), LTT(I), avg(f),
        # volume(I), total_sell(I), total_buy(I), open(f), close(f), high(f), low(f)
        try:
            (
                _,
                _,
                segment,
                security_id,
                ltp,
                ltq,
                ltt,
                avg_price,
                volume,
                total_sell,
                total_buy,
                open_,
                close_,
                high,
                low,
            ) = struct.unpack("<BHBIfHIfIIIffff", message[:50])
        except struct.error:
            return {}
        key = self._key_for(segment, security_id)
        ohlc = {
            "open": _money(open_),
            "high": _money(high),
            "low": _money(low),
            "close": _money(close_),
            "volume": float(volume) if volume else None,
        }
        row = {
            "instrument_key": key,
            "ltp": _money(ltp),
            "bid": None,
            "ask": None,
            "spread": None,
            "volume": float(volume) if volume else None,
            "oi": None,
            "ohlc": ohlc,
            "depth": {"bid": [], "ask": []},
            "depth_levels": 0,
            "greeks": None,
            "timestamp": from_market_clock(float(ltt)) if ltt else None,
            "recv_mono": mono,
            "recv_utc": utc,
            "source": "ws",
            "feed_union": "quote",
            "mode": self.mode,
            "ladder_status": self.LADDER_NONE,
            "depth_expected": False,
            "ltp_mono": mono,
            "last_trade_ts": from_market_clock(float(ltt)) if ltt else None,
            "close_price": _money(close_),
        }
        return {key: row}

    def _sanitize_depth(self, depth_binary: bytes) -> tuple[list[dict], list[dict], str]:
        """Parse 5-level depth from the 100-byte binary blob."""
        bids: list[dict] = []
        asks: list[dict] = []
        packet_format = "<IIHHff"
        packet_size = struct.calcsize(packet_format)
        for i in range(5):
            start_idx = i * packet_size
            end_idx = start_idx + packet_size
            if end_idx > len(depth_binary):
                break
            bq, aq, bo, ao, bp, ap = struct.unpack(
                packet_format, depth_binary[start_idx:end_idx]
            )
            if bp:
                bids.append(
                    {"price": _money(bp), "quantity": int(bq), "orders": int(bo)}
                )
            if ap:
                asks.append(
                    {"price": _money(ap), "quantity": int(aq), "orders": int(ao)}
                )
        status = self._ladder_status(bids, asks)
        return bids, asks, status

    @staticmethod
    def _ladder_status(bids: list[dict], asks: list[dict]) -> str:
        if not bids and not asks:
            return DhanWebSocketWrapper.LADDER_NONE
        if not bids or not asks:
            return DhanWebSocketWrapper.LADDER_ONE_SIDED
        best_bid = bids[0]["price"]
        best_ask = asks[0]["price"]
        if best_bid >= best_ask:
            return DhanWebSocketWrapper.LADDER_CROSSED
        return DhanWebSocketWrapper.LADDER_OK

    def _parse_depth(self, message: bytes, mono: float, utc: str) -> Dict[str, dict]:
        # <BHBIf100s: type, H, segment(B), security_id(I), LTP(f), 100s depth
        try:
            _, _, segment, security_id, ltp, depth_binary = struct.unpack(
                "<BHBIf100s", message[:112]
            )
        except struct.error:
            return {}
        bids, asks, status = self._sanitize_depth(depth_binary)
        key = self._key_for(segment, security_id)
        # A depth frame always carries a depth book; an empty one is blank,
        # not structurally ladder-less (unlike a ticker/quote frame).
        if not bids and not asks:
            status = self.LADDER_BLANK
        row = {
            "instrument_key": key,
            "ltp": _money(ltp),
            "bid": _money(bids[0]["price"]) if bids else 0.0,
            "ask": _money(asks[0]["price"]) if asks else 0.0,
            "spread": round(asks[0]["price"] - bids[0]["price"], 4) if bids and asks else None,
            "volume": None,
            "oi": None,
            "ohlc": {},
            "depth": {"bid": bids, "ask": asks},
            "depth_levels": len(bids) + len(asks),
            "greeks": None,
            "timestamp": None,
            "recv_mono": mono,
            "recv_utc": utc,
            "source": "ws",
            "feed_union": "depth",
            "mode": self.mode,
            "ladder_status": status,
            "depth_expected": True,
            "ltp_mono": mono,
            "last_trade_ts": None,
            "close_price": None,
        }
        return {key: row}

    def _parse_full(self, message: bytes, mono: float, utc: str) -> Dict[str, dict]:
        # <BHBIfHIfIIIIIIffff100s: quote fields + depth + OI fields
        try:
            (
                _,
                _,
                segment,
                security_id,
                ltp,
                ltq,
                ltt,
                avg_price,
                volume,
                total_sell,
                total_buy,
                oi,
                oi_day_high,
                oi_day_low,
                open_,
                close_,
                high,
                low,
                depth_binary,
            ) = struct.unpack("<BHBIfHIfIIIIIIffff100s", message[:162])
        except struct.error:
            return {}
        bids, asks, status = self._sanitize_depth(depth_binary)
        key = self._key_for(segment, security_id)
        # A full frame always carries a depth book; an empty one is blank.
        if not bids and not asks:
            status = self.LADDER_BLANK
        ohlc = {
            "open": _money(open_),
            "high": _money(high),
            "low": _money(low),
            "close": _money(close_),
            "volume": float(volume) if volume else None,
        }
        row = {
            "instrument_key": key,
            "ltp": _money(ltp),
            "bid": _money(bids[0]["price"]) if bids else None,
            "ask": _money(asks[0]["price"]) if asks else None,
            "spread": round(asks[0]["price"] - bids[0]["price"], 4) if bids and asks else None,
            "volume": float(volume) if volume else None,
            "oi": float(oi) if oi else None,
            "ohlc": ohlc,
            "depth": {"bid": bids, "ask": asks},
            "depth_levels": len(bids) + len(asks),
            "greeks": None,
            "timestamp": from_market_clock(float(ltt)) if ltt else None,
            "recv_mono": mono,
            "recv_utc": utc,
            "source": "ws",
            "feed_union": "full",
            "mode": self.mode,
            "ladder_status": status,
            "depth_expected": True,
            "ltp_mono": mono,
            "last_trade_ts": from_market_clock(float(ltt)) if ltt else None,
            "close_price": _money(close_),
        }
        return {key: row}

    def _parse_oi(self, message: bytes, mono: float, utc: str) -> Dict[str, dict]:
        try:
            _, _, segment, security_id, oi = struct.unpack("<BHBII", message[:12])
        except struct.error:
            return {}
        key = self._key_for(segment, security_id)
        row = {
            "instrument_key": key,
            "ltp": None,
            "bid": None,
            "ask": None,
            "spread": None,
            "volume": None,
            "oi": float(oi) if oi else None,
            "ohlc": {},
            "depth": {"bid": [], "ask": []},
            "depth_levels": 0,
            "greeks": None,
            "timestamp": None,
            "recv_mono": mono,
            "recv_utc": utc,
            "source": "ws",
            "feed_union": "oi",
            "mode": self.mode,
            "ladder_status": self.LADDER_NONE,
            "depth_expected": False,
            "ltp_mono": mono,
            "last_trade_ts": None,
            "close_price": None,
        }
        return {key: row}

    def _parse_prev_close(self, message: bytes, mono: float, utc: str) -> Dict[str, dict]:
        try:
            _, _, segment, security_id, prev_close, _prev_oi = struct.unpack(
                "<BHBIfI", message[:16]
            )
        except struct.error:
            return {}
        key = self._key_for(segment, security_id)
        ohlc = {"close": float(prev_close) if prev_close else None}
        row = {
            "instrument_key": key,
            "ltp": None,
            "bid": None,
            "ask": None,
            "spread": None,
            "volume": None,
            "oi": None,
            "ohlc": ohlc,
            "depth": {"bid": [], "ask": []},
            "depth_levels": 0,
            "greeks": None,
            "timestamp": None,
            "recv_mono": mono,
            "recv_utc": utc,
            "source": "ws",
            "feed_union": "prev_close",
            "mode": self.mode,
            "ladder_status": self.LADDER_NONE,
            "depth_expected": False,
            "ltp_mono": mono,
            "last_trade_ts": None,
            "close_price": float(prev_close) if prev_close else None,
        }
        return {key: row}

    def _retain_ladder(self, key: str, incoming: dict) -> dict:
        """Partial frames must not erase the honest ladder."""
        status = str(incoming.get("ladder_status") or self.LADDER_NONE)
        if status == self.LADDER_OK:
            return incoming
        if incoming.get("depth_expected"):
            self._blank_ladder_counts[key] = (
                self._blank_ladder_counts.get(key, 0) + 1
            )
        previous = self._quotes.get(key)
        if previous is None or not self._has_two_sided_book(previous):
            return incoming
        merged = dict(previous)
        for field in (
            "ltp",
            "volume",
            "oi",
            "ohlc",
            "recv_mono",
            "recv_utc",
            "mode",
            "feed_union",
            "last_trade_ts",
            "close_price",
            "depth_expected",
        ):
            merged[field] = incoming.get(field)
        merged["ltp_mono"] = incoming.get("recv_mono")
        merged["ladder_status"] = f"kept:{status}"
        return merged

    @staticmethod
    def _has_two_sided_book(row: dict) -> bool:
        depth = row.get("depth") or {}
        return bool(depth.get("bid")) and bool(depth.get("ask"))
