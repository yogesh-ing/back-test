# Improvement Backlog — Execution Edge & Live Reliability

**Status:** open · **Created:** 2026-11-28 · **Live target:** ~3–4 weeks out
**Scope:** system-level work that sharpens the edge — execution quality, loss cutting, measurement.
**Excludes:** new strategies, portfolio/backtest features, ML, extra brokers, UI redesign.

**How to use this file:** Part A tracks the carry-over gaps (G1–G8) and where each one lands.
Part B holds the **eight features (F1–F8)** as mini-PRDs. The next step for each is an architecture
sketch + task plan; they are written to be taken **two or three at a time**, not all at once.

---

## 0. What already exists — do not rebuild it

Verified against the code, not the docs. Several "obvious" features are already half-built; the work
is usually harden-and-wire, not greenfield.

| Capability | Where | State |
|---|---|---|
| Idempotent leg submit (journal lookup by `(intent_id, leg_index)`) | `options/live_trading.py:842-856` | **Built** — retry reuses the known order id |
| Per-order reconcile + uncertain state | `live_trading.py:894 _settle`, `945 _mark_uncertain`, `1009 _reconcile` | **Built** |
| BUY-before-SELL sequencing for mixed-side structures | `live_trading.py:481-490` (generic side sort) | **Built** for open; close is short-first (`:577`) |
| Pre-trade margin on the live path | `live_trading.py:356 _validate_pretrade_margin` | **Built** |
| Parity / junk-LTP / impossible-IV screen | `options/chain_filter.py::screen_chain_rows` | **Built, but only wired into the chain-history writer** (`chain_history.py:33`) — not execution |
| Aggregate Greeks, concentration, correlation | `intelligence/service.py::greeks/concentration/correlation_matrix` | **Built, reporting only** |
| Pre-trade limit checks | `options/margin.py::PreTradeRiskCheck` | **Built, wired only on the UI order path** (`web/options_api.py:452`) |
| Kill switch state | `risk_limits.yaml`, `api/segments_store.py` | **Built as a flag**; no flatten path/drill |
| Deterministic replay | `docs/OPTIONS-DETERMINISTIC-REPLAY.md` | Available — use it instead of a backtest claim |

---

# Part A — Carry-over gaps and where each lands

| ID | Gap | Disposition |
|---|---|---|
| **G1** | Paper margin can never refuse a credit structure (`net_cost` negative; `total_margin_used` has no wing credit) | **Prerequisite fix, land before F5.** ~½ day. Every exposure number F5 computes is meaningless on a margin model that reports ₹0 for a condor. |
| **G2** | Exit atomicity unproven for 3–4 legs (code is right; tests predate multi-leg) | **Absorbed: F8 task 1.** A flatten drill on an untested close path proves nothing. |
| **G3** | Dead surface from `directional_options` (spawn UI 6, persistence 1, conformance 2, F821) | **Standalone chore, week 1.** Unblocks UI verification for every feature that surfaces a decision. Not absorbed — it touches nothing these features own. |
| **G4** | Gate trend axis is a 200-daily-bar SMA on an intraday entry | **Absorbed: F4.** Closes when the intraday nowcast replaces the axis. |
| **G5** | Shadow-mode decisions not persisted | **Absorbed: F7 stream A** (decision evidence). |
| **G6** | **The lint gate is red *and* hides.** Measured 2026-11-28: `flake8 src/` reports **360 findings at HEAD** and `test_flake8_baseline_is_clean` fails — while `test_lint_baseline.py` starts with `importorskip("flake8")`, so in any env without flake8 it skips and the redness stays invisible. (My earlier "3 E501s" was one file, not the baseline.) | **Policy first** (fix all 360, or freeze a real baseline file), then make skip == failure. **M**, not S. |
| **G7** | Naked straddle/strangle/theta share the defined-risk ceiling | **Absorbed: F5** (`is_defined_risk` becomes an input to the caps). |
| **G8** | No written live-promotion criteria | **Standalone process item, week 4 exit gate.** |

**Only G1 is a true prerequisite.** Nothing else blocks a feature; the rest either dissolve into one
or are day-one chores.

---

# Part B — Eight features

Each entry: intent → today/gap → why it earns its keep → design sketch → **foolproofing** (how the
feature itself fails) → done-when → dependencies.

---

## F1 — ExecutionSequencer

**Intent:** stop paying the spread by default; never hold an unhedged leg.

**Today:** `_prepare_broker_order` (`live_trading.py:1078`) defaults to **MARKET**, and when a quote
exists it prices at ask (BUY) / bid (SELL) — i.e. it always crosses, best case one tick of limit.
BUY-first sequencing already exists for mixed-side structures.
**Gap:** no passive posting, no escalation ladder, no per-leg priority, no "how much is this leg
worth crossing for" concept.

**Earns its keep:** a condor collects ~40–60 points. Four legs crossed at 4–6 points of spread cost
gives away a third of the gross edge. This is the largest controllable P&L delta in the system and it
is strategy-agnostic.

**Design sketch**
- `ExecutionPlan` per structure: per-leg `priority` (protection | premium), `entry_style`
  (passive → mid → cross), `max_cross_points` (edge budget), `timeout_ms`.
- Protection legs (BUY wings) take liquidity immediately — they are the risk cap.
- Premium legs post at bid+tick (SELL), escalate mid, then cross — bounded by `max_cross_points`.
- One shared "edge budget" per structure: total slippage across legs may not exceed X % of the
  structure's credit; breach ⇒ abandon instead of filling worse.
- Behind a config flag; default `cross` (today's behaviour) until F7 says passive pays.

**Foolproofing**
- Escalation must be **cancel-then-place**, never amend-in-place on a leg already partially filled;
  a partial fill changes the plan (that leg is done, work the rest).
- Timeouts measured on the *broker's* timestamps, not wall clock in the loop.
- Never leave the system long a wing with an unfilled short: if premium legs fail, unwind the wings
  (or hold the defined-risk structure deliberately — decide, don't drift).
- Kill switch: any escalation must abort if the kill switch engages mid-sequence.

**Done when:** a paper run of a 4-leg structure shows per-leg `entry_style` transitions with an edge
budget that aborts cleanly; a forced 3× spread widens the cost but never the loss beyond
`max_loss_inr`; and `cross` mode is byte-identical to today's behaviour.

**Depends on:** F3 (order tracking), F7-lite (fill data to tune it). **Effort:** L · **Risk:** medium.

**Open questions:** per-leg or per-structure edge budget? Do we ever *want* to pay for wings (yes,
always)? Minimum quantity/tick granularity for NIFTY vs BANKNIFTY.

---

## F2 — ChainQualityGate

**Intent:** never open a structure into a chain we don't trust.

**Today:** `options/chain_filter.py::screen_chain_rows` already rejects parity violations, LTP off
the book and impossible IV — but only for the research capture (`chain_history.py`). Paper broker
refuses only `fill_price <= 0`; live prices off whatever the quote says.
**Gap:** no spread-width criterion, no staleness criterion, and no reuse at execution time.

**Earns its keep:** the 2026-11-08 junk-ask incident is the proof. A garbage print converts a +ve
edge into a −ve one in the moment of entry — and parity checks can *find* alpha (trade the cheaper
synthetic instead of both legs).

**Design sketch**
- `ChainQualityGate.check(chain, legs, now)` → `Pass | Warn | Refuse(reasons)`.
- Reuse `screen_chain_rows` for parity/LTP/IV; add per-leg: spread ≤ X % of premium, bid/ask not
  crossed/absent, quote age ≤ `max_age_ms`.
- Modes `off | shadow | enforce` (same shape as the regime gate, same lesson: never trust a brand-new
  filter).
- Runs in the bridge before submission **and** in the paper broker's fill pricing, so paper and live
  see the same screen.

**Foolproofing**
- A thin but legitimate market must not be permanently un-tradable: WARN + an operator-visible
  override, not a silent block.
- Staleness needs the feed's own timestamp; if absent, treat as unknown (abstain) not fresh.
- The gate must never *price* — it only refuses; pricing stays where it is.

**Done when:** parity-violating and stale-quote chains are refused at entry in enforce mode;
cash/positions unchanged on refusal (reuse the rollback suite's `_snapshot()`); shadow mode records
the refusal it would have made.

**Architecture:** [`docs/adr/ADR-02-chain-quality-gate.md`](adr/ADR-02-chain-quality-gate.md) —
extract the `chain_filter` predicates, add spread + staleness, pure function at two call sites
(not a provider proxy), ship in `shadow`.

**Depends on:** nothing (can start immediately). **Effort:** M · **Risk:** low.

**Open questions:** spread threshold as % of premium or % of ATM? Do we fail the structure or just the
offending leg's style (cross instead of passive)?

---

## F3 — OrderLifecycle

**Intent:** the internal book and the broker's book never disagree, even after a disconnect.

**Today:** genuinely good — idempotent submit via journal lookup, `_settle`, `_mark_uncertain`,
per-order `_reconcile`, WS order-update events.
**Gap:** no **boot-time/periodic position reconciliation** (broker positions vs open structures), no
terminal-state ledger query surface, and no coverage of 3–4-leg structures in the live suite.

**Earns its keep:** the largest real-world loss mode is not a bad signal, it's an orphaned leg after a
timeout, a duplicate submit, or a half-seen reconnect. P&L cannot be trusted if the two books differ.

**Design sketch**
- `PositionReconciler`: on boot, on reconnect, and every N minutes — diff `broker.get_positions()`
  against `_structures`/`PaperBroker._positions`; classify (matched / missing-at-broker /
  unknown-at-broker); auto-quarantine unknown positions and raise an alert.
- `OrderLedger`: append-only with terminal states (`NEW → ACK → PARTIAL → FILLED | CANCELLED |
  REJECTED | UNKNOWN`), queryable by `client_order_id`; UNKNOWN is a state, never a guess.
- Extend the live suite to a 4-leg mixed-side structure (wings first, rollback on a mid-sequence
  rejection).

**Foolproofing**
- Reconciliation must never *auto-close* a position it doesn't recognise — quarantine + alert only.
  Automatic fixes on a mismatch are how a small bug becomes a large loss.
- Clock skew: match orders on broker ids, never on timestamps.
- The ledger must be append-only; corrections are new rows.
- If reconciliation can't reach the broker, that is `UNVERIFIED`, not `OK`.

**Done when:** killing the process mid-structure and restarting yields one of {fully booked, fully
flat} and never a half structure; a synthetic unknown position is quarantined, not adopted; a 4-leg
live-path test proves wings-first + rollback.

**Architecture:** [`docs/adr/ADR-03-order-lifecycle.md`](adr/ADR-03-order-lifecycle.md) — reconciliation
diffs and classifies but never repairs; quarantine lives in the DB; the ledger is a query over
`orders`/`fills`, not a second writer; and the prerequisite is a broker `get_positions()` surface that
does not exist yet (`brokers/base.py:261` only has `get_order_book()`).

**Depends on:** nothing. **Effort:** L · **Risk:** medium — it touches the code path that places
orders, so it needs replay/dry-run coverage first.

**Open questions:** quarantine store — DB table or in-memory + alert? Reconciliation interval vs
rate limits from the broker?

---

## F4 — VolNowcast (intraday regime state)

**Intent:** replace a 200-daily-bar SMA with something that means something at 09:45.

**Today:** `intelligence/factors.py::trend_factor(window=200)` on daily closes; RV is a daily
estimate. The regime gate exposes `block_trending_market`, which therefore rarely fires.
**Gap:** no intraday realised-vol nowcast, no intraday trend state, no IV percentile for sizing.

**Earns its keep:** for a vol seller the only edge measure that matters is implied vs *recent*
realised. It also feeds F5 (sizing) and F6 (thresholds). Closes G4 honestly.

**Design sketch**
- `intraday_rv(closes_5m, span)` → EWMA realised vol (annualised), plus a short-horizon trend state
  (e.g. sign/magnitude of the last N-bar drift, or an ADX over intraday bars — whichever we can
  defend).
- Two new inputs surfaced into the factor set: `iv_vs_intraday_rv` (edge) and `iv_percentile`
  (rank of current IV vs trailing window).
- The gate's trend axis reads the intraday state; the old daily factor stays for the daily view.
- All thresholds ship in `shadow` first.

**Foolproofing**
- Bar alignment: 5-min bars must be closed bars only, IST-aware (`MARKET-STATUS-SPEC`).
- First 15 minutes: RV from 3 bars is noise — abstain, don't guess.
- Gap handling across sessions (overnight) must not annualise a single overnight jump.
- Never let a nowcast *sizing* change (F5) go live before the nowcast itself is in shadow for long
  enough to compare against outcomes.

**Done when:** the factor set exposes the two new inputs with sources named; an intraday trending
session flips the gate's axis to `trending` (a test fixture, not a live day); and a comparison report
exists for daily-factor vs intraday-factor disagreement.

**Depends on:** nothing hard; F5/F6 consume it. **Effort:** M · **Risk:** low.

**Open questions:** which intraday trend measure do we defend (drift vs ADX vs slope)? Recompute per
bar or per entry attempt? Do we need an IV percentile at all, or just the edge?

---

## F5 — ExposureGovernor

**Intent:** the fourth correlated short-vol structure becomes impossible to open.

**Today:** one gate (`PreTradeRiskGate`) answers for both paths — the engine and the dashboard run the
same rulebook over the same book, and the aggregate budget is wired (ADR-01 steps 1–5). What remains:
Greeks/vega/delta caps are still computed but unenforced, the aggregate only binds across structures
that share a book (see the progress note), and `shadow → enforce` is unflipped.
**Gap:** exposure caps beyond declared loss, and a shared book so the aggregate binds across runners.

**Earns its keep:** three "different" structures on one expiry are one bet. This is the cheapest
drawdown reduction in the set — and it is pure plumbing once G1 is honest.

**Design sketch**
- **G1 first:** `structure_capped` structures reserve `max_loss_inr × qty` (already declared, bounded
  by the plugin's own guard) instead of a net-cost check; undefined-risk structures reserve per the
  existing rules and are tagged `is_defined_risk=False` (G7).
- Caps, all configurable and all pre-trade: net vega per underlying, net delta per underlying,
  structures per expiry/underlying, **max-loss-in-flight** as % of capital, defined vs undefined
  pools separate.
- Combined payoff: aggregate open structures into one curve at spot ±1/2/3 % and show worst case;
  cap it. (Legs and strikes are already modelled — this is arithmetic.)
- Vol-targeted sizing: lots scale inversely with IV percentile (needs F4).

**Foolproofing**
- Fail-closed on unknown: if the exposure numbers can't be computed (no marks, stale chain), the
  trade is refused, not waved through.
- Caps must be measured against *capital actually available*, not the notional book, or the system
  will believe it has room it doesn't.
- Beware the ratchet: a cap that counts open structures but never releases on close will silently
  halt trading. Test the release path explicitly.
- Every refusal must be attributable (`which cap, what value, what limit`) — a mute "rejected" is
  indistinguishable from a bug.

**Done when:** a credit structure is refused when capital is short (proving G1); a second structure
that breaches net vega is refused with the cap named; closing a structure releases the room; the
combined payoff worst case is asserted in a test.

**Progress:** ADR-01 **steps 1–5 landed** — (1) `PortfolioBudget` + the `portfolio:` rulebook block load and validate fail-closed (16 tests); (2) every booked structure now carries `declared_max_loss_inr` (scaled by quantity) and `is_defined_risk`, persisted with the legs so the budget can be rebuilt after a restart without a migration (10 tests); (3) `RiskBudget` sums the open book on every check into two pools, with pool / per-expiry / unattributed refusals and a `summarise()` view (18 tests); (4) the paper broker's margin number is now reservation-based, with a `margin_breakdown()` that keeps 'declared', 'notional' and 'unattributed' apart (9 tests); (5) the gate judges the aggregate and both entry paths call it — a fifth structure in one expiry is refused on the engine path and by the dashboard, with the same code (16 tests). **Blocker for enforce:** a runner holds one structure and builds its own paper book, so concurrent structures only share a budget when runners share an account — one paper account per mode is now the prerequisite for step 6.

**Shared account landed (step 6 prerequisite, 19 tests):** `options/account_book.py` fans every runner's broker of one mode into one book; the runner registers by `instance_id` and leaves on stop only when flat. Two findings worth remembering: broker-minted structure ids collide across brokers (dedupe on broker identity, never on id), and weak references let a stopped runner's open risk disappear. Remaining gap: cash is still per runner, so two runners can spend the same rupee.

**Architecture:** [`docs/adr/ADR-01-risk-budget.md`](adr/ADR-01-risk-budget.md) — one `RiskBudget`
derived from the open book (never a counter), reservations stored on the structure, YAML `portfolio`
block, shadow before enforce.

**Depends on:** **G1 (must land first)**, F4 for vol targeting. **Effort:** M (after G1) · **Risk:** low.

**Open questions:** capital base — available cash or equity? Do caps apply to paper too (yes, that's
the point)? Per-runner or per-underlying?

---

## F6 — CircuitBreakers

**Intent:** stop opening when the day is breaking faster than a daily cap can see.

**Today:** a daily loss cap concept exists in the kill switch/risk limits; no loss-velocity measure,
no event calendar (`grep event_calendar` → nothing).
**Gap:** both.

**Earns its keep:** the highest drawdown-per-line-of-code item in the list. A daily cap by definition
arrives after the loss; loss *velocity* is the signature of a regime break. Event windows (RBI, Fed,
CPI, expiry, budget) are exactly when a 300-point wing isn't enough.

**Design sketch**
- `LossVelocity`: rolling windows (5/15/60 min) over MTM deltas; breach ⇒ halt new entries for a
  cooldown, alert. Distinct from the daily cap; both stay.
- `EventCalendar`: static YAML (`config/events.yaml`) — date, IST window, severity, action
  (block | halve size | warn). Resolved against the market clock.
- Breaker state is visible per runner (the existing `pause_reason` machinery already surfaces this).

**Foolproofing**
- Flapping: require N consecutive observations above threshold, and a cooldown before re-arming.
- MTM staleness must not create fake velocity — reuse the staleness rules, refuse to measure on stale
  marks rather than measuring noise.
- Calendar times are IST wall-clock; expiry day is a *session* property, not a timestamp.
- Breakers halt *entries* only; they must never silently close positions (that's F8).

**Done when:** a simulated 15-minute loss above threshold halts entries and records the reason; a
calendar block prevents entry in its window and does nothing outside it; no breaker can fire twice in
one minute.

**Depends on:** F4 (for vol-aware thresholds) optional. **Effort:** S/M · **Risk:** low.

**Open questions:** velocity measured on structure MTM or portfolio MTM? Do we halve size before a
known event or only block? Who can override a calendar block, and is it audited?

---

## F7 — EvidenceLedger

**Intent:** every rupee of edge and every refusal is attributable — evidence, not vibes.

**Today:** `intent_journal` records decided/submitted order events; slippage analytics exist but for
backtests (`analytics/`); the gate's decision lives in memory on the runner (G5).
**Gap:** per-leg fill quality, edge-after-costs, attribution, MAE/MFE, and persisted entry decisions.

**Earns its keep:** without it F1 can't be tuned, F5's effectiveness can't be judged, and "the strategy
works" is unfalsifiable. It's also what makes live promotion a decision instead of a hope.

**Design sketch**
- **Stream A — decisions:** one row per entry attempt: strategy, mode, observed levels/chain quality,
  decision, reasons, code/param version, config hash. (Absorbs G5.)
- **Stream B — fills:** per leg, modelled vs filled, slippage points and ₹, fees; aggregated per
  structure into `edge_after_costs`, split by side, time-of-day, spread bucket, VIX bucket.
- **Stream C — outcomes:** MAE/MFE per structure, exit reason, and attribution (theta / delta / vega /
  slippage / fees) using the existing Greeks.
- One writer, batched, async — never on the trading thread.

**Foolproofing**
- Telemetry must never block or fail a trade: bounded queue, drop-and-count, no exceptions escaping.
- Timestamps in UTC with the market clock's source recorded.
- Version stamping must be automatic (git sha + config hash), not hand-maintained.
- Attribution is an *estimate* — label it, don't present it as accounting truth.
- Retention: enough for calibration (≥ 3 months), not unbounded.

**Done when:** a paper session produces all three streams; `edge_after_costs` reconciles to the
broker's realized P&L within a stated tolerance; a query answers "why didn't it enter at 10:12" from
persisted rows alone.

**Architecture:** [`docs/adr/ADR-04-evidence-ledger.md`](adr/ADR-04-evidence-ledger.md) — three
streams (decisions / fills / outcomes) through one bounded-queue writer off the trading thread; stream A
hooks the pre-trade gate, which ADR-01 turned into a value precisely so this would be cheap; versioning
is stamped automatically; retention is 90 days + a JSONL export.

**Depends on:** nothing (A can ship alone in a day). **Effort:** M/L · **Risk:** low.

**Open questions:** DB tables schema (migration vs JSONL first)? Attribution method (reprice-on-market
vs Greeks decomposition) — pick one and label it.

---

## F8 — FlattenDrill + kill-switch semantics

**Intent:** know exactly what the kill switch does, and prove it under load.

**Today:** `kill_switch_engaged_on_boot` exists as config; `close_structure` is atomic per structure
(price-all-then-close-all). No documented semantics, no flatten-all path, no drill.
**Gap:** semantics + integration + rehearsal. (Absorbs G2.)

**Design sketch**
- Define and document: `block` (no new entries) vs `flatten` (close everything) vs `both`, and what
  happens to open orders.
- `flatten_all(reason)`: iterate structures, `close_structure` each, wings/shorts in the safe order,
  collect failures, never abort the whole flatten on one failure — record and continue.
- **Task 1 = G2:** the close-atomicity tests for 3- and 4-leg structures (zero quote on any leg ⇒
  structure stays open, no fees, no cash move).
- Drill: a scripted paper session — open N structures, engage kill switch, flatten, assert flat +
  reconcile + time-to-flat recorded.

**Foolproofing**
- A flatten is the one operation that must not be atomic per *portfolio*: one bad structure must not
  prevent the other nine from closing.
- Partial closes must be recorded, not lost: a leg that fails to close leaves an explicit
  `UNCLOSED` state + alert.
- Flatten during a feed outage must fall back to broker positions rather than internal marks.
- Re-entrancy: pressing it twice must not double-close (idempotent by structure status).

**Done when:** the drill runs green from a cold start, produces a time-to-flat number, ends with
broker == internal book, and the semantics are written where an operator will find them.

**Depends on:** G2 (as task 1), F3 for the reconciliation half. **Effort:** S/M · **Risk:** low.

**Open questions:** is flatten allowed outside market hours (expiry settlement)? Who is authorised —
any UI user or only live-unlocked? Target time-to-flat SLA?

---

## Review pack

The plans for architecture review live in [`docs/plans/`](plans/options-hardening-review-pack.md) — one document per feature,
a consistent template (evidence → design → rollout → acceptance → risks → decisions needed), and a
single ranked list of the decisions awaiting sign-off. ADRs remain the decision record for anything
touching the order path; the pack links to them rather than paraphrasing.

---

## Dependency map and suggested order

```
G1 ──► F5 (caps)  ─────────────► sizing (F4)
F2 (independent)                    ▲
F3 ──► F1 (needs order tracking)    │
F7-A ──► F1 (needs fill data to tune), F6/F5 (thresholds)
F4 ──► F5, F6                       │
G2 ──► F8 ◄── F3 (reconciliation) ──┘
```

| Week | Bunch | Why this order |
|---|---|---|
| 1 | **G1 + F2 + G3/G6 chores** | Make paper honest and entry screened; chores are hours not days, and they unblock verification |
| 2 | **F3 + F7-A** | The two load-bearing foundations: safe order lifecycle, and evidence to judge everything else |
| 3 | **F1 + F8** | Execution quality on top of F3/F7, and a flatten drill on top of G2/F3 |
| 4 | **F5 + F6 + F4(→shadow)** | Caps and breakers on truthful numbers; nowcast enters shadow, not enforcement |
| Post-live | F7-B/C, F4 enforcement, vol targeting | Calibrate with real fills and real decisions |

Two or three at a time, as planned. Nothing in this list needs a backtest.

---

## Explicit non-goals

- No new strategies, no ML, no parameter optimisation before F7 exists to judge it.
- No options backtest engine (standing decision) — deterministic replay covers execution determinism.
- No multi-broker or UI work this cycle.
- No `MultiLegStrategyBase` refactor (settled: wait for plugin #4).
