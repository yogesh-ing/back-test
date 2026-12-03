# DHAN WebSocket Market Feed — Implementation Plan

Goal: Add a DhanHQ WebSocket market-feed wrapper so Dhan streams real-time
market data like Upstox (`upstox_ws_wrapper.py`), as a shadow broker alongside
mStock. Do NOT touch or replace mStock login.

## Context (already done — do not redo)
- `src/backtest/brokers/dhan.py` — Dhan broker (auth + orders) exists, registered
- `src/backtest/data/dhan_live_feed.py` — Dhan REST OHLC/candles feed exists
- Dhan is registered in `session_manager.py`, `brokers.yaml`, `segments.yaml`,
  `data_sources.yaml`, `source_tags.py`
- `.env.example` has `DHAN_API_KEY`

## What's missing
- No WebSocket feed wrapper for Dhan (`dhan_ws_wrapper.py` does not exist).
  Upstox has `upstox_ws_wrapper.py`; Dhan only polls REST.

## Tasks (one at a time)

1. [x] Create branch `feature/dhan-ws-market-feed` + this plan file
2. [ ] Implement `src/backtest/data/dhan_ws_wrapper.py` — `DhanWebSocketWrapper`
   mirroring `UpstoxWebSocketWrapper` interface
   (`start`/`subscribe`/`unsubscribe`/`get_quote`/`is_connected`/`close`/
   `add_tick_listener`), speaking Dhan's binary WS protocol per
   `reference-code/DhanHQ-py-main/src/dhanhq/marketfeed.py`
   (wss://api-feed.dhan.co v2, RequestCode 15 ticker / 17 quote / 21 full).
3. [ ] Write `tests/test_dhan_ws_wrapper.py` — mocked websocket, no network,
   no credentials.
4. [ ] Run lint + typecheck + new tests; fix any findings.
5. [ ] (Later, separate task) Wire `dhan_ws` into the feed bus / source tags so
   runners can subscribe to the WS feed; add `DHAN_WS_URL` to `.env.example`.

## Constraints
- mStock login untouched (no edits to `mstock.py` or its auth flow).
- Fail-closed: no credentials → no socket connect; credentials never logged.
- Follow `backtest.timekeeping` (aware UTC via `iso_utc(now_utc())`).
