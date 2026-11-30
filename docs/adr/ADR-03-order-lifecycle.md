# ADR-03 — The two books must never disagree, even after a disconnect

**Status:** proposed — **plan only, no code** · **Date:** 2026-11-28 · **Owner:** execution
**Backlog:** B2.1 (F3) · **Depends on:** nothing · **Enables:** F1 (execution quality), F8 (flatten drill), F5 (capital truth)

---

## 1. Context

The largest real-world loss mode is not a bad signal. It is an orphaned leg after a submit timeout, a
duplicate submit after a reconnect, or a position the platform cannot see. P&L cannot be trusted while
the internal book and the broker's book can differ.

`options/live_trading.py` is already good and this ADR must not "improve" it into something worse:

| Already there | Where |
|---|---|
| Idempotent submit keyed on the journal (a replayed bar cannot double-submit) | `_submit_leg` + `intent_key` / `dedupe_key` (`intent_journal.py:74`, `:113`) |
| Deterministic client order ids, `{prefix}-{structure_id[:8]}-{leg_index}` | `live_trading.py:1121` |
| Per-order settlement and an explicit *uncertain* state | `_settle` (`:894`), `_mark_uncertain` (`:945`) |
| Per-order reconciliation from WS updates then order history | `_reconcile` (`:1009`), `find_ws_order_update` (`:1013`) |
| Wings-first sequencing with rollback on a mid-sequence failure | multi-leg entry (`trading.py`, `test_multi_leg_atomic_entry.py`) |
| A journal that already names UNKNOWN and RECONCILED as states | `intent_journal.py:52-53` |

The gaps are narrower than "build an order manager", and they are all about *positions*, not orders:

1. **No position-level reconciliation.** `_reconcile` fixes one *order* when a WS message arrives. If a
   message never arrives, nothing ever compares "what I think I hold" against "what the broker says I
   hold". There is no boot-time reconciliation, no reconnect reconciliation, no periodic sweep.
2. **The broker gateway cannot report positions.** `brokers/base.py:261` exposes `get_order_book()`
   and nothing else — no `get_positions()`, no net-quantity surface, on either `mstock.py` or `base.py`.
   So the reconciler has nothing to diff against until that exists.
3. **`UNKNOWN` is a state with no owner.** `_mark_uncertain` records it faithfully; nothing sweeps a
   stale UNKNOWN to a terminal state, so an orphan can sit in uncertainty forever, silently.
4. **4-leg structures are untested on the live path.** Wings-first ordering is proven for spreads; a
   mixed-side 4-leg sequence with a mid-sequence rejection is not.
5. **`orders` has no `client_order_id`.** `db/models.py:398` stores `order_id`, `status`, and
   `filled_quantity`, but not the id the platform actually mints — so "find this order" is a scan, and
   a ledger keyed on client id cannot exist yet.

## 2. Decision

### 2.1 Reconciliation diffs, classifies, and reports — it never repairs

Three outcomes, and only three:

- **matched** — one broker position line and one internal structure leg agree on contract and net qty.
- **missing at broker** — I hold it, the broker does not. Either my book is stale (a close I never
  applied) or the leg never filled. Cannot be resolved by guessing.
- **unknown at broker** — the broker holds something I have no structure for: an orphan, a manual
  intervention, or a fill whose event was lost.

**Unknown positions are quarantined and alerted. They are never adopted into the book, and never
auto-closed.** Adoption would book a position with made-up entry price and cost basis; auto-close
would trade a mismatch into a loss. A human — or a later, better-informed reconciliation — resolves it.

If the broker cannot be reached, the result is `UNVERIFIED`, never `OK`. An unreachable broker is the
single most likely cause of a missing position, so treating "no data" as "no problem" inverts the
evidence.

### 2.2 The order ledger is a query, not a second writer

`orders` + `fills` + `option_intent_events` already carry the facts. The ledger adds:

- `client_order_id` (and an index) to `orders`, backfilled from `option_intent_events` where it can be;
- a **terminal-state vocabulary** the existing `status` column is constrained to:
  `NEW → ACK → PARTIAL → FILLED | CANCELLED | REJECTED | UNKNOWN`;
- one read model: `get_order(client_order_id) → state, fills[], timings`, assembled from those rows.

No new table. A second writer would be a second truth, and the whole point of this ADR is that there
is one.

### 2.3 Quarantine lives in the database

A quarantine that disappears on restart is not a quarantine. New append-only table
`option_quarantine` (structure_id?, contract, net qty, broker, first_seen, last_seen, source, state
`open|resolved`) — written by the reconciler, resolved only by an explicit operator action, never by
the reconciler itself.

### 2.4 Reconciliation triggers

| Trigger | Why |
|---|---|
| Boot, before any bridge is allowed to trade | A restart is exactly when the book is least trustworthy |
| WS reconnect | The gap is where events were lost |
| Timer (`reconcile_interval_seconds`, default 300) | Catches a lost event on a quiet session |
| Any `UNKNOWN` older than `uncertain_timeout_seconds` (default 60) | Turns a silent orphan into an alert |

Reconcile is cheap enough to run on a timer *only* if the broker surface is cheap; see §6.

## 3. Data model

```text
option_quarantine (
  quarantine_id, broker, contract (symbol), net_quantity,
  first_seen_utc, last_seen_utc, source ('boot'|'reconnect'|'timer'|'order'),
  state ('open'|'resolved'), resolved_by, resolved_at_utc, note
)

orders  + client_order_id (indexed), status constrained to the §2.2 vocabulary
fills   + (already has) reference_price, slippage_bps, slippage_amount, fees
```

`PositionReconciler` is pure over its inputs — `(broker_positions, internal_legs) → Report` — so the
classification is testable without a broker, exactly like `RiskBudget` after ADR-01.

## 4. Landing plan

Each slice is independently shippable and reverts to the current behaviour on its own.

### B2.1.a — Broker position surface *(prerequisite, small)*

- `brokers/base.py`: `get_positions() → list[BrokerPosition]` (symbol, net qty, avg price, product),
  default implementation raising `NotSupported` so a gateway that cannot answer says so.
- `brokers/mstock.py`: implement from the REST positions endpoint; map to the same shape.
- `brokers/mock.py` + paper adapter: implement from the internal book, so the reconciler is testable
  end-to-end without a venue.
- **Merge gate:** paper adapter returns its own book (round-trip test); a gateway without the surface
  returns `UNVERIFIED` rather than raising into the trading path.

### B2.1.b — `PositionReconciler` + quarantine *(the core)*

- Pure classifier + `Report{matched, missing_at_broker, unknown_at_broker, unverified}`.
- Persistence: `option_quarantine` table + migration; writer is append-only.
- Alerts reuse `manager.get_alerts()`; a quarantined position raises once per quarantine, not per sweep.
- Wiring: boot (before trading), reconnect, timer, stale-UNKNOWN sweep.
- **Merge gate:** a synthetic unknown position is quarantined and **not** adopted; a synthetic missing
  leg is reported and **not** auto-closed; an unreachable broker yields `UNVERIFIED` and the runner
  keeps trading (this is a reporting layer, not a halt) — unless `halt_on_unverified: true`.
- **Non-goal:** automatic repair of any kind.

### B2.1.c — Order ledger query surface

- `client_order_id` column + index + backfill; status vocabulary constants; `get_order()` read model.
- **Merge gate:** an order submitted, acked, partially filled and cancelled reads back with all four
  states in order, from persisted rows alone, with no WS session available.

### B2.1.d — 4-leg live-path acceptance

- Extend the live suite: mixed-side 4-leg structure, wings first, a mid-sequence rejection on leg 3 →
  rollback unwinds legs 1–2 in reverse; a kill/restart mid-structure yields {fully booked, fully flat},
  never a half structure.
- **Merge gate:** the kill test is run against the paper broker (deterministic) and the live adapter
  with a mock venue (no real money, no network).

## 5. What this does not do

- No order router, no smart order types, no queue-position games (that is F1).
- No pooling of capital — ADR-01 §7 left cash per runner and this ADR does not change it.
- No auto-repair, no auto-adopt, no auto-close. Explicitly and permanently.
- No reconciliation against a second data source (e.g. contract notes) — the broker's REST view is the
  only external truth this ADR trusts.

## 6. Open questions

- **Rate limits.** How often can `mstock` be polled for positions without hitting limits? If the
  endpoint is expensive, the timer default of 300 s may be too aggressive and boot/reconnect-only may
  be the honest default. Measure before choosing the default.
- **Quarantine resolution UX.** Who clears it, and with what evidence? A CLI verb is probably enough;
  a UI is not in scope this cycle.
- **Should `missing at broker` halt trading?** Leaning no for `UNVERIFIED`, yes for a *confirmed*
  missing leg (a structure that believes it is hedged but is not). Decide with real reconciliation
  output, not on the whiteboard.
- **Does the paper path reconcile against the DB too?** It should — a restart that rehydrates a
  different book from the DB than the broker had is the same failure with a friendlier name.
