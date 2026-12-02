"""DhanHQ v2 Market Feed wrapper — binary frame codec + surface.

SYNTHETIC DATA, CLEARLY LABELLED: every number here is a literal this test wrote
into a struct-packed frame and then read back. Nothing here is market data,
nothing here proves the feed is live, and none of it may be quoted as evidence
of what Dhan sent. What it proves is the decode path: the checked-in struct
layouts (per ``reference-code/DhanHQ-py-main/src/dhanhq/marketfeed.py``)
serialize into frames the wrapper parses into the mStock-compatible row
vocabulary.

No socket, no network, no credentials: :class:`DhanWebSocketWrapper` is
exercised through ``_ingest`` and the public surface, with ``websocket``
stubbed where a real connection would be needed.
"""

from __future__ import annotations

import struct
import threading

import pytest

from backtest.data.dhan_ws_wrapper import (
    DhanFeedError,
    DhanSubscriptionLimitError,
    DhanWebSocketWrapper,
    MODE_FULL,
    MODE_QUOTE,
    MODE_TICKER,
    REQUEST_FULL,
    REQUEST_QUOTE,
    REQUEST_TICKER,
    SEGMENT_NSE_EQ,
    SEGMENT_IDX,
    MODE_REQUEST_CODE,
)

#: NSE_EQ security id used throughout (synthetic, not a real scrip).
SEC_ID = "2885"
#: NIFTY index security id (synthetic).
NIFTY_ID = "11957"


# ---------------------------------------------------------------------------
# frame builders (Dhan binary protocol, marketfeed.py)
# ---------------------------------------------------------------------------


def ticker_frame(segment=1, security_id=SEC_ID, ltp=2500.0, ltt=1762412340):
    """Type 2 = ticker: <BHBIfI (16 bytes)."""
    return struct.pack("<BHBIfI", 2, 0, int(segment), int(security_id), float(ltp), int(ltt))


def quote_frame(
    segment=1,
    security_id=SEC_ID,
    ltp=2500.0,
    ltq=100,
    ltt=1762412340,
    avg=2499.0,
    volume=5000,
    total_sell=0,
    total_buy=0,
    open_=2490.0,
    close=2500.0,
    high=2510.0,
    low=2480.0,
):
    """Type 4 = quote: <BHBIfHIfIIIffff (50 bytes)."""
    return struct.pack(
        "<BHBIfHIfIIIffff",
        4, 0, int(segment), int(security_id), float(ltp), int(ltq), int(ltt),
        float(avg), int(volume), int(total_sell), int(total_buy),
        float(open_), float(close), float(high), float(low),
    )


def depth_levels(levels):
    """5 depth packets of <IIHHff padded to 100 bytes."""
    blob = b"".join(
        struct.pack("<IIHHff", bq, aq, bo, ao, float(bp), float(ap))
        for bq, bo, aq, ao, bp, ap in levels
    )
    return blob.ljust(100, b"\0")


def depth_frame(segment=1, security_id=SEC_ID, ltp=2500.0, levels=None):
    """Type 3 = market depth: <BHBIf100s (112 bytes)."""
    blob = depth_levels(levels or [])
    return struct.pack("<BHBIf100s", 3, 0, int(segment), int(security_id), float(ltp), blob)


def full_frame(
    segment=1,
    security_id=SEC_ID,
    ltp=2500.0,
    ltq=100,
    ltt=1762412340,
    avg=2499.0,
    volume=5000,
    total_sell=0,
    total_buy=0,
    open_=2490.0,
    close=2500.0,
    high=2510.0,
    low=2480.0,
    oi=210000,
    levels=None,
):
    """Type 8 = full: <BHBIfHIfIIIIIIffff100s (162 bytes)."""
    blob = depth_levels(levels or [])
    return struct.pack(
        "<BHBIfHIfIIIIIIffff100s",
        8, 0, int(segment), int(security_id), float(ltp), int(ltq), int(ltt),
        float(avg), int(volume), int(total_sell), int(total_buy),
        int(oi), int(oi), int(oi),   # oi, oi_day_high, oi_day_low
        float(open_), float(close), float(high), float(low),
        blob,
    )


def oi_frame(segment=1, security_id=SEC_ID, oi=210000):
    """Type 5 = OI: <BHBII (12 bytes)."""
    return struct.pack("<BHBII", 5, 0, int(segment), int(security_id), int(oi))


def prev_close_frame(segment=1, security_id=SEC_ID, prev_close=2480.0, prev_oi=0):
    """Type 6 = prev close: <BHBIfI (16 bytes)."""
    return struct.pack(
        "<BHBIfI", 6, 0, int(segment), int(security_id), float(prev_close), int(prev_oi)
    )


def status_frame(segment=1, status=1):
    """Type 7 = market status: <BHBI (8 bytes)."""
    return struct.pack("<BHBI", 7, 0, int(segment), int(status))


def disconnect_frame(code=807):
    """Type 50 = server disconnect: <BHBIH (10 bytes)."""
    return struct.pack("<BHBIH", 50, 0, 1, 0, int(code))


TWO_SIDED = [
    (75, 0, 525, 0, 2499.45, 2500.90),
    (225, 0, 150, 0, 2499.30, 2500.95),
    (150, 0, 75, 0, 2499.25, 2501.00),
    (150, 0, 225, 0, 2499.20, 2501.05),
    (225, 0, 75, 0, 2499.10, 2501.10),
]


@pytest.fixture
def wrapper():
    return DhanWebSocketWrapper(
        access_token="synthetic-token-not-a-secret", client_id="synthetic-client"
    )


# ---------------------------------------------------------------------------
# 1. codec: each frame type -> sanitized row
# ---------------------------------------------------------------------------


class TestFrameCodec:
    def test_ticker_row(self, wrapper):
        rows = wrapper._ingest(ticker_frame(ltp=2500.50, ltt=1762412340))
        row = rows[f"{SEGMENT_NSE_EQ}:{SEC_ID}"]
        assert row["ltp"] == pytest.approx(2500.50)
        assert row["bid"] is None and row["ask"] is None
        assert row["ladder_status"] == wrapper.LADDER_NONE
        assert row["depth_levels"] == 0
        assert row["feed_union"] == "ticker"
        assert row["source"] == "ws"
        assert row["timestamp"] is not None

    def test_quote_row_carries_ohlc(self, wrapper):
        rows = wrapper._ingest(quote_frame(ltp=2500.50, volume=5000, open_=2490.0, close=2500.50))
        row = rows[f"{SEGMENT_NSE_EQ}:{SEC_ID}"]
        assert row["ltp"] == pytest.approx(2500.50)
        assert row["volume"] == pytest.approx(5000.0)
        assert row["ohlc"]["open"] == pytest.approx(2490.0)
        assert row["ohlc"]["close"] == pytest.approx(2500.50)
        assert row["depth_levels"] == 0

    def test_depth_two_sided_book_is_ok(self, wrapper):
        rows = wrapper._ingest(depth_frame(ltp=2500.50, levels=TWO_SIDED))
        row = rows[f"{SEGMENT_NSE_EQ}:{SEC_ID}"]
        assert row["ladder_status"] == wrapper.LADDER_OK
        assert row["bid"] == pytest.approx(2499.45)
        assert row["ask"] == pytest.approx(2500.90)
        assert row["spread"] == pytest.approx(1.45)
        assert row["depth_levels"] == 10
        assert row["ltp"] == pytest.approx(2500.50)
        assert row["feed_union"] == "depth"

    def test_zero_price_levels_are_dropped(self, wrapper):
        levels = TWO_SIDED[:3] + [(0, 0, 0, 0, 0.0, 0.0), (0, 0, 0, 0, 0.0, 0.0)]
        row = wrapper._ingest(depth_frame(levels=levels))[f"{SEGMENT_NSE_EQ}:{SEC_ID}"]
        assert row["depth_levels"] == 6
        assert all(x["price"] > 0 for x in row["depth"]["bid"] + row["depth"]["ask"])

    def test_crossed_book(self, wrapper):
        crossed = [(75, 0, 525, 0, 2500.90, 2499.45)] + TWO_SIDED[1:]
        row = wrapper._ingest(depth_frame(levels=crossed))[f"{SEGMENT_NSE_EQ}:{SEC_ID}"]
        assert row["ladder_status"] == wrapper.LADDER_CROSSED

    def test_one_sided_book(self, wrapper):
        one = [(75, 0, 0, 0, 2499.45, 0.0)]  # a bid level, no asks
        row = wrapper._ingest(depth_frame(levels=one))[f"{SEGMENT_NSE_EQ}:{SEC_ID}"]
        assert row["ladder_status"] == wrapper.LADDER_ONE_SIDED
        assert row["bid"] == pytest.approx(2499.45) and row["ask"] == 0.0

    def test_empty_ladder_is_blank(self, wrapper):
        row = wrapper._ingest(depth_frame(levels=[]))[f"{SEGMENT_NSE_EQ}:{SEC_ID}"]
        assert row["ladder_status"] == wrapper.LADDER_BLANK
        assert row["depth_levels"] == 0

    def test_full_frame_carries_depth_and_oi(self, wrapper):
        rows = wrapper._ingest(full_frame(ltp=2500.50, oi=210000, levels=TWO_SIDED))
        row = rows[f"{SEGMENT_NSE_EQ}:{SEC_ID}"]
        assert row["ladder_status"] == wrapper.LADDER_OK
        assert row["bid"] == pytest.approx(2499.45)
        assert row["ask"] == pytest.approx(2500.90)
        assert row["oi"] == pytest.approx(210000.0)
        assert row["feed_union"] == "full"

    def test_oi_frame(self, wrapper):
        rows = wrapper._ingest(oi_frame(oi=210000))
        row = rows[f"{SEGMENT_NSE_EQ}:{SEC_ID}"]
        assert row["oi"] == pytest.approx(210000.0)
        assert row["ladder_status"] == wrapper.LADDER_NONE

    def test_prev_close_frame(self, wrapper):
        rows = wrapper._ingest(prev_close_frame(prev_close=2480.0))
        row = rows[f"{SEGMENT_NSE_EQ}:{SEC_ID}"]
        assert row["ohlc"]["close"] == pytest.approx(2480.0)
        assert row["close_price"] == pytest.approx(2480.0)

    def test_status_frame_records_segment(self, wrapper):
        wrapper._ingest(status_frame(segment=1, status=1))
        assert wrapper.segment_status.get("NSE_EQ") == "1"

    def test_disconnect_frame_records_error(self, wrapper):
        wrapper._ingest(disconnect_frame(code=807))
        assert wrapper.last_error is not None and "807" in wrapper.last_error
        assert "expired" in wrapper.last_error

    def test_unknown_frame_type_is_ignored(self, wrapper):
        rows = wrapper._ingest(bytes([99, 0, 0, 0]))
        assert rows == {}


# ---------------------------------------------------------------------------
# 2. row shape + clock
# ---------------------------------------------------------------------------


class TestRowShapeAndClock:
    def test_row_exposes_the_mstock_field_names(self, wrapper):
        row = wrapper._ingest(depth_frame(levels=TWO_SIDED))[f"{SEGMENT_NSE_EQ}:{SEC_ID}"]
        for field in (
            "ltp", "bid", "ask", "spread", "volume", "oi", "ohlc", "depth",
            "depth_levels", "greeks", "timestamp", "recv_mono", "recv_utc",
            "source", "mode", "ladder_status", "ltp_mono", "last_trade_ts",
            "close_price", "feed_union", "depth_expected", "instrument_key",
        ):
            assert field in row, field
        assert row["source"] == "ws"
        assert row["instrument_key"] == f"{SEGMENT_NSE_EQ}:{SEC_ID}"
        assert row["mode"] == MODE_FULL
        assert set(row["depth"]) == {"bid", "ask"}
        assert row["recv_utc"].endswith("+00:00")

    def test_recv_utc_states_its_own_clock(self, wrapper):
        row = wrapper._ingest(depth_frame(levels=TWO_SIDED))[f"{SEGMENT_NSE_EQ}:{SEC_ID}"]
        assert row["recv_utc"].endswith("+00:00")

    def test_index_key_has_no_ladder_by_schema(self, wrapper):
        rows = wrapper._ingest(ticker_frame(segment=0, security_id=NIFTY_ID, ltp=24593.85))
        row = rows[f"{SEGMENT_IDX}:{NIFTY_ID}"]
        assert row["ladder_status"] == wrapper.LADDER_NONE
        assert row["ltp"] == pytest.approx(24593.85)
        assert row["depth_levels"] == 0


# ---------------------------------------------------------------------------
# 3. ladder retention: partial frames must not erase the honest book
# ---------------------------------------------------------------------------


class TestLadderRetention:
    def test_ticker_delta_keeps_last_honest_ladder(self, wrapper):
        wrapper._ingest(depth_frame(levels=TWO_SIDED), recv_mono=100.0,
                        recv_utc="2026-11-06T03:45:00+00:00")
        kept = wrapper._ingest(ticker_frame(ltp=2510.0), recv_mono=200.0,
                               recv_utc="2026-11-06T03:46:00+00:00")[
            f"{SEGMENT_NSE_EQ}:{SEC_ID}"
        ]
        assert kept["ladder_status"].startswith("kept:")
        assert kept["ltp"] == pytest.approx(2510.0)
        assert kept["bid"] == pytest.approx(2499.45), "ladder retained, not invented"
        assert kept["ltp_mono"] == 200.0

    def test_first_frame_without_ladder_is_served_as_arrived(self, wrapper):
        row = wrapper._ingest(ticker_frame(ltp=11.55))[f"{SEGMENT_NSE_EQ}:{SEC_ID}"]
        assert row["ladder_status"] == wrapper.LADDER_NONE
        assert row["depth_levels"] == 0


# ---------------------------------------------------------------------------
# 4. subscription messages + limits
# ---------------------------------------------------------------------------


class TestSubscriptionAndLimits:
    def test_build_subscription_message_shape(self, wrapper):
        msg = wrapper.build_subscription_message(
            [f"{SEGMENT_NSE_EQ}:{SEC_ID}", f"{SEGMENT_IDX}:{NIFTY_ID}"], REQUEST_FULL
        )
        assert msg["RequestCode"] == REQUEST_FULL
        assert msg["InstrumentCount"] == 2
        ids = {(i["ExchangeSegment"], i["SecurityId"]) for i in msg["InstrumentList"]}
        assert (SEGMENT_NSE_EQ, SEC_ID) in ids
        assert (SEGMENT_IDX, NIFTY_ID) in ids

    def test_request_code_per_mode(self, wrapper):
        assert MODE_REQUEST_CODE[MODE_TICKER] == REQUEST_TICKER
        assert MODE_REQUEST_CODE[MODE_QUOTE] == REQUEST_QUOTE
        assert MODE_REQUEST_CODE[MODE_FULL] == REQUEST_FULL

    def test_full_mode_refuses_over_ceiling(self, wrapper):
        with pytest.raises(DhanSubscriptionLimitError):
            wrapper.check_limits([f"{SEGMENT_NSE_EQ}:{i}" for i in range(2001)], MODE_FULL)
        wrapper.check_limits([f"{SEGMENT_NSE_EQ}:{i}" for i in range(2000)], MODE_FULL)

    def test_unknown_mode_refused_at_construction(self):
        with pytest.raises(ValueError):
            DhanWebSocketWrapper(access_token="t", client_id="c", mode="bogus")

    def test_redact_ws_url_strips_credentials(self):
        url = "wss://api-feed.dhan.co?version=2&token=secret&clientId=abc&authType=2"
        clean = DhanWebSocketWrapper._redact_ws_url(url)
        assert "secret" not in clean and "abc" not in clean
        assert "version=2" in clean
        assert clean.endswith("authType=<redacted>")


# ---------------------------------------------------------------------------
# 5. cache generations: no row outlives the socket
# ---------------------------------------------------------------------------


class _FakeWs:
    """Just enough socket for _on_open: a place for the sub frames to land."""

    def __init__(self):
        self.frames = []

    def send(self, payload):
        self.frames.append(payload)


class TestCacheGenerations:
    def test_reconnect_starts_a_new_cache_generation(self, wrapper):
        key = f"{SEGMENT_NSE_EQ}:{SEC_ID}"
        wrapper._ingest(depth_frame(levels=TWO_SIDED))
        assert wrapper.get_quote(key) is not None
        wrapper._on_open(_FakeWs())  # the socket came back
        assert wrapper.get_quote(key) is None
        assert wrapper.last_any_tick_mono() == 0.0

    def test_resubscribe_frame_still_goes_out_after_purge(self, wrapper):
        ws = _FakeWs()
        wrapper._keys = [f"{SEGMENT_NSE_EQ}:{SEC_ID}"]
        wrapper._on_open(ws)
        assert len(ws.frames) == 1
        import json

        body = json.loads(ws.frames[0])
        assert body["RequestCode"] == REQUEST_FULL
        assert body["InstrumentList"][0]["SecurityId"] == SEC_ID

    def test_forget_token_drops_the_cached_row(self, wrapper):
        key = f"{SEGMENT_NSE_EQ}:{SEC_ID}"
        wrapper._ingest(depth_frame(levels=TWO_SIDED))
        assert wrapper.get_quote(key) is not None
        assert wrapper.forget_token(key) is True
        assert wrapper.get_quote(key) is None
        assert wrapper.forget_token(key) is False

    def test_unsubscribe_purges_the_cached_row(self, wrapper):
        key = f"{SEGMENT_NSE_EQ}:{SEC_ID}"
        wrapper._keys = [key]
        wrapper._app = _FakeWs()  # _mutate_keys needs a connected socket
        wrapper._ingest(depth_frame(levels=TWO_SIDED))
        wrapper.unsubscribe([key])
        assert wrapper.get_quote(key) is None
        assert wrapper.ws_subscribed_tokens() == []

    def test_change_mode_requires_connected_socket(self, wrapper):
        with pytest.raises(DhanFeedError):
            wrapper.change_mode([f"{SEGMENT_NSE_EQ}:{SEC_ID}"], MODE_TICKER)


# ---------------------------------------------------------------------------
# 6. coalesced tick bus
# ---------------------------------------------------------------------------


class TestTickBus:
    def test_listeners_receive_coalesced_row_batches(self, wrapper):
        got = {}
        done = threading.Event()

        def listener(batch):
            got.update(batch)
            done.set()

        wrapper._coalesce_s = 0.0
        wrapper.add_tick_listener(listener)
        wrapper._ingest(depth_frame(levels=TWO_SIDED))
        assert done.wait(timeout=2.0), "tick bus never delivered a batch"
        key = f"{SEGMENT_NSE_EQ}:{SEC_ID}"
        assert set(got) == {key}
        assert got[key]["ladder_status"] == wrapper.LADDER_OK
        wrapper.close()

    def test_a_crashing_listener_cannot_kill_the_bus(self, wrapper):
        good = {}
        done = threading.Event()

        def bad(batch):
            raise RuntimeError("listener bug")

        def listener(batch):
            good.update(batch)
            done.set()

        wrapper._coalesce_s = 0.0
        wrapper.add_tick_listener(bad)
        wrapper.add_tick_listener(listener)
        wrapper._ingest(depth_frame(ltp=2500.50, levels=TWO_SIDED))
        assert done.wait(timeout=2.0), "bus died with the crashing listener"
        assert good[f"{SEGMENT_NSE_EQ}:{SEC_ID}"]["ltp"] == pytest.approx(2500.50)
        wrapper.close()

    def test_removed_listeners_stop_receiving(self, wrapper):
        calls = []
        done = threading.Event()

        def listener(batch):
            calls.append(batch)
            done.set()

        wrapper._coalesce_s = 0.0
        wrapper.add_tick_listener(listener)
        wrapper.remove_tick_listener(listener)
        wrapper._ingest(depth_frame(levels=TWO_SIDED))
        done.wait(timeout=0.3)
        assert calls == []
        wrapper.close()


# ---------------------------------------------------------------------------
# 7. lifecycle surface with a stubbed socket (no network, no token)
# ---------------------------------------------------------------------------


class TestLifecycleSurface:
    def test_start_builds_socket_url_and_subscribes(self, wrapper, monkeypatch):
        captured = {}
        frames = []
        blocker = threading.Event()

        class _FakeWebSocketApp:
            def __init__(self, url, **_kwargs):
                captured["url"] = url

            def send(self, payload):
                frames.append(payload)

            def run_forever(self, **_kwargs):
                blocker.wait()  # block until close() sets the event

            def close(self):
                blocker.set()

        monkeypatch.setattr(
            "backtest.data.dhan_ws_wrapper.websocket.WebSocketApp", _FakeWebSocketApp
        )
        wrapper.start([f"{SEGMENT_NSE_EQ}:{SEC_ID}"], MODE_FULL)
        # simulate the socket opening (the real _session_loop calls _on_open)
        wrapper._on_open(wrapper._app)
        assert wrapper.is_connected() is True
        url = captured["url"]
        assert url.startswith("wss://api-feed.dhan.co?version=2&token=")
        assert "token=" in url and "clientId=" in url and "authType=2" in url
        assert len(frames) == 1
        import json

        body = json.loads(frames[0])
        assert body["RequestCode"] == REQUEST_FULL
        assert body["InstrumentList"][0]["SecurityId"] == SEC_ID
        wrapper.close()
        blocker.set()

    def _fake_app_with_frames(self):
        frames = []

        class _App:
            def send(self, payload):
                frames.append(payload)

            def close(self):
                pass

        return _App(), frames

    def test_subscribe_adds_keys_mid_session(self, wrapper):
        app, frames = self._fake_app_with_frames()
        wrapper._app = app
        wrapper._connected.set()
        wrapper._keys = [f"{SEGMENT_NSE_EQ}:{SEC_ID}"]
        wrapper.subscribe([f"{SEGMENT_IDX}:{NIFTY_ID}"], MODE_QUOTE)
        assert wrapper.ws_subscribed_tokens() == [
            f"{SEGMENT_NSE_EQ}:{SEC_ID}",
            f"{SEGMENT_IDX}:{NIFTY_ID}",
        ]
        assert len(frames) == 1
        import json

        body = json.loads(frames[0])
        assert body["RequestCode"] == REQUEST_QUOTE
        assert body["InstrumentList"][0]["SecurityId"] == NIFTY_ID

    def test_unsubscribe_removes_key_and_purges_row(self, wrapper):
        app, frames = self._fake_app_with_frames()
        wrapper._app = app
        wrapper._connected.set()
        wrapper.mode = MODE_QUOTE
        wrapper._keys = [
            f"{SEGMENT_NSE_EQ}:{SEC_ID}",
            f"{SEGMENT_IDX}:{NIFTY_ID}",
        ]
        wrapper._ingest(depth_frame(segment=0, security_id=NIFTY_ID, levels=TWO_SIDED))
        assert wrapper.get_quote(f"{SEGMENT_IDX}:{NIFTY_ID}") is not None
        wrapper.unsubscribe([f"{SEGMENT_IDX}:{NIFTY_ID}"])
        assert wrapper.ws_subscribed_tokens() == [f"{SEGMENT_NSE_EQ}:{SEC_ID}"]
        assert wrapper.get_quote(f"{SEGMENT_IDX}:{NIFTY_ID}") is None
        assert len(frames) == 1
        import json

        body = json.loads(frames[0])
        assert body["RequestCode"] == REQUEST_QUOTE + 1  # unsubscribe = code + 1

    def test_get_quote_returns_none_when_unsubscribed(self, wrapper):
        assert wrapper.get_quote(f"{SEGMENT_NSE_EQ}:{SEC_ID}") is None

    def test_credential_missing_raises_without_socket(self):
        with pytest.raises(DhanFeedError):
            DhanWebSocketWrapper(access_token=None, client_id=None)._socket_url()
