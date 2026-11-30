# F8 — FlattenDrill and kill-switch semantics: implementation plan

**Status:** plan for architecture review · **Backlog:** F8 (absorbs G2) · **Effort:** M · **Risk:** medium
**Design record:** this document · **Depends on:** B2.1.a broker positions (landed), ADR-03 reconciliation
**Blocks:** nothing

---

## 1. Why

The one operation you cannot debug while you need it is the flatten. Today the platform has most of the
mechanism and none of the rehearsal: nobody can state, without reading code, what the kill switch
actually does, what happens to open orders, and what "flat" is measured against.

## 2. What exists today (verified — narrower gap than the backlog entry says)

| Fact | Where |
|---|---|
| `flatten_all(reason, mode)` iterates every runner, **collects per-runner detail**, best-effort flattens the dashboard book, persists state | `forward/portfolio_manager.py:3181` |
| `emergency_flatten_all` exists with a halt latch, deliberately distinct from `flatten_all` | `portfolio_manager.py` |
| Single-structure flatten on the bridge / runner | `options_bridge.py:1106`, `paper_runner.py:2531` |
| `close_structure` is atomic per structure (price all legs, then close all) | `paper_trading.py` `close_structure` |
| Kill switch exists as a **boot posture** only (`kill_switch.engaged_on_boot`) | `config/risk_limits.yaml` |
| Broker positions can now be read, including with the feed dead | **B2.1.a, landed** (`get_positions()`) |

So the gap is: **semantics, failure record-keeping, fallback, and rehearsal.** Not a flatten-all path.

## 3. Proposed design

### 3.1 Semantics first (this is the deliverable)

One documented definition, in config as an enum rather than in prose:

```yaml
kill_switch:
  engaged_on_boot: false
  action: block            # block | flatten | both
  cancel_open_orders: true # before flattening; a resting order can re-open a flattened leg
```

Definitions, written into the config comments and the runbook:

| Action | Entries | Open positions | Open orders |
|---|---|---|---|
| `block` | refused for the session | untouched | untouched |
| `flatten` | refused | closed at mark (best effort) | cancelled first if `cancel_open_orders` |
| `both` | refused | closed | cancelled first |

Anything else is undefined behaviour, and undefined behaviour is what we are removing.

### 3.2 Per-leg failure must be a state, not a log line

`close_structure` failing on one leg currently rolls back the close and logs. During a *flatten*, that
outcome needs to be durable:

- a structure that cannot be closed gets `UNCLOSED` recorded on the structure and persisted, with the
  failing leg, the quote state, and the reason;
- an alert is raised once per structure, not per retry;
- the flatten **continues** to the other structures — this is the one operation that must not be atomic
  per portfolio (a bad structure may not block nine good ones).

### 3.3 Flatten with a dead feed

If quotes are stale or absent, `close_structure` cannot price. Today that means "cannot flatten". With
B2.1.a there is now an external truth: fall back to **broker positions** to enumerate what must be
closed, and mark the close-at-market as market order (never invented prices, never an internal mark
presented as executable).

### 3.4 The drill (G2 + rehearsal)

A scripted paper session, runnable as a test and by an operator:

```text
drill:
  1. open N structures (default 4, mixed defined/undefined risk)
  2. engage the kill switch with action=flatten
  3. cancel open orders, flatten all
  4. assert: every structure closed OR explicitly UNCLOSED; positions == []
  5. reconcile broker vs internal (ADR-03) and require status in {matched, unverified}
  6. record time_to_flat, legs_closed, failures, and the reconcile report
```

`time_to_flat` is the metric that matters in an emergency and the one nobody measures today.

### 3.5 G2 folded in

Close-atomicity tests for **3- and 4-leg** structures: zero quote on any leg ⇒ structure stays open, no
fees charged, no cash moved, no partial leg closed. (2-leg cases exist; this closes the gap.)

## 4. Interfaces and data

- `config/risk_limits.yaml`: `kill_switch.action`, `cancel_open_orders` (policy, reviewed in a diff).
- `StructurePosition.state` gains `UNCLOSED` (+ persisted via the existing `legs`/structure record, no
  migration needed if stored as a status string).
- `options/flatten.py`: `flatten_book(brokers, reason, ...) -> FlattleReport` — a pure-ish orchestrator
  over injected closures, so it can be tested without a real venue.
- Drill entry point: `python -m backtest.options.flatten_drill` (paper only; refuses in live mode).

## 5. Rollout

1. Semantics doc + config enum, no behaviour change (`action: block` default preserves today).
2. `UNCLOSED` state + alerts + tests.
3. Broker-position fallback, with the reconcile report attached.
4. Drill harness + G2 atomicity tests; run on paper weekly (a drill that has never run is a rumour).

## 6. Acceptance criteria (falsifiable)

- **A1** `action: block` refuses entries and touches nothing else (legs, orders, marks unchanged).
- **A2** `action: flatten` cancels resting orders first, then closes; a resting order that would have
  re-opened a leg cannot survive the flatten (test with a deliberately slow cancel).
- **A3** One structure that cannot be closed does not prevent the others; it is recorded `UNCLOSED`
  with its failing leg and one alert.
- **A4** With all quotes withdrawn, the flatten still enumerates positions from the broker and closes
  at market — or records `UNCLOSED`, never silently reports success.
- **A5** 3- and 4-leg close-atomicity: a zero quote on any leg leaves the structure open, fees unchanged,
  cash unchanged.
- **A6** The drill asserts flat-or-UNCLOSED, reconciles, and reports `time_to_flat`; a drill run in live
  mode refuses to start.

## 7. Risks and mitigations

| Risk | Mitigation |
|---|---|
| A partial flatten leaves an unhedged short | Wings last on unwind for credit structures; `UNCLOSED` + alert; reconcile after flatten |
| Cancel-then-flatten is slow in a fast market | Parallel cancels with a bounded timeout; time_to_flat measured, not assumed |
| Someone "improves" flatten into an auto-repair | A3/A4 assert explicit failure states; ADR-03 forbids auto-repair of quarantine |
| Drill rot — written once, never run | Weekly paper drill + an alert if the last successful drill is older than N days |

## 8. Alternatives considered and rejected

- **Flatten via the strategy's own exit path.** Slower, and it respects stop rules that no longer apply
  in an emergency. Rejected.
- **Retry-until-flat.** An unbounded retry loop during an outage is how a flatten becomes a hang.
  Bounded attempts, explicit `UNCLOSED`.
- **Atomic flatten of the whole portfolio.** One unclosable structure would block everything. Rejected
  in favour of per-structure atomicity and portfolio-level continuation.

## 9. Decisions the reviewer is asked to make

1. **What should `flatten` do about an `UNCLOSED` structure after the attempt** — leave it, retry once on
   the next mark cycle, or escalate to the operator's phone? I lean: one automatic retry, then escalate.
2. **Should the kill switch be able to fire `flatten` automatically** (e.g. from F6 velocity), or must a
   human always initiate a flatten? I lean: human only. Confirm — this is the single largest authority
   decision in the backlog.
3. **`cancel_open_orders: true` as default** — agree? A live resting order can silently re-open what we
   just closed.
4. **UNCLOSED persistence** as a status string on the existing structure row (no migration), versus a
   dedicated table with attempt history.

## 10. Out of scope

- Partial flatten by underlying, by strategy, or by risk class (whole-book this cycle).
- Auto-flatten on breaker (see §9.2 — I do not propose it).
- Any UI beyond the existing pause/flatten buttons; drill output is a report, not a screen.
