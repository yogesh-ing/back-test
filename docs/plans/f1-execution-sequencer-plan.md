# F1 — ExecutionSequencer: implementation plan

**Status:** plan for architecture review · **Backlog:** F1 · **Effort:** L · **Risk:** medium
**Design record:** this document · **Depends on:** F3 (cancels need order tracking), F7-B (fill data to tune)
**Blocks:** nothing, but the P&L delta is the largest in the backlog

---

## 1. Why

A condor collects ~40–60 points. Four legs crossed at 4–6 points of spread gives away roughly a third of
the gross edge, on every trade, forever. No signal improvement in the backlog competes with that.

Only three of the eight features are strategy-agnostic P&L changes; this is one of them.

## 2. What exists today (verified)

| Fact | Where |
|---|---|
| Orders default to **MARKET**; when a quote exists the price is ask (BUY) / bid (SELL) — i.e. the code always crosses | `options/live_trading.py:1078` `_prepare_broker_order` |
| Mixed-side structures already submit **BUY legs first** (`protection first`) with rollback on failure | `test_multi_leg_atomic_entry.py`, wings-first sequencing |
| Per-leg client order ids are deterministic: `{prefix}-{structure_id[:8]}-{leg_index}` | `live_trading.py:1121` |
| No concept of *how much a leg is worth crossing for* | — (grep `max_cross`, `passive`, `post_only` → nothing) |

So the sequencer is not missing — the **pricing policy** is. Today it is "pay up immediately, always".

## 3. Proposed design

One `ExecutionPlan` per structure, derived from geometry, never authored per strategy:

```text
ExecutionPlan
  legs: [LegPlan]           # one per leg, in submit order
  edge_budget_points: float # total slippage the structure may pay vs mid
  edge_budget_inr: float    # the same budget priced, for the journal
  timeout_ms: int           # per leg, measured on BROKER timestamps
  on_unhedged: 'unwind' | 'hold'   # explicit, never defaulted

LegPlan
  priority: 'protection' | 'premium'
  entry_style: 'passive' -> 'mid' -> 'cross'   # ladder, not a single choice
  max_cross_points: float
```

Rules:

1. **Protection legs cross immediately.** Bought wings *are* the risk cap; a penny saved there is a
   rupee of unbounded risk. Declared `priority='protection'`, never escalates — it starts at `cross`.
2. **Premium legs post passively** (SELL at bid+tick, BUY at ask−tick), escalate to `mid` after
   `passive_timeout_ms`, then `cross` — but only within `max_cross_points` **and** the structure's
   shared edge budget.
3. **The edge budget is per structure, not per leg.** A leg that would breach it is abandoned, and an
   abandoned premium leg triggers `on_unhedged`: either unwind the protection legs or hold the
   structure deliberately. The decision is written in the plan; the code never "drifts" into holding an
   unhedged short.
4. **Escalation is cancel-then-place.** Never amend a leg that has already partially filled — a partial
   fill means that leg is done and the remaining quantity is a new decision. Amending in place is how a
   plan silently becomes a different plan.
5. **Clocks are the broker's.** A timeout judged on our wall clock is a timeout judged on our own
   scheduling jitter.
6. **Kill switch aborts mid-sequence**, before the next place call, and the abort path is the same as
   any other failure (rollback or explicit hold).

### Configuration

```yaml
execution_sequencer:
  enabled: false            # false => today's behaviour, byte-identical
  default_style: cross      # cross | passive_ladder
  passive_timeout_ms: 800
  mid_timeout_ms: 800
  edge_budget_pct_of_credit: 15   # premium legs may spend at most this much of gross credit
  on_unhedged: unwind
```

`enabled: false` must produce **byte-identical orders** to today — that is the rollback guarantee and a
test, not an aspiration.

## 4. Interfaces and data

- `options/execution_plan.py` — `ExecutionPlan`, `LegPlan`, `plan_for(intent)` (pure).
- `LiveOptionTrader._prepare_broker_order` consults the plan instead of hard-coding MARKET.
- `paper_trading.py` gains the same policy so paper and live measure the same thing (a paper test that
  fills everything at mid is not evidence about a live ladder).
- Outcomes go to F7 stream B (`fills` slippage columns) — this feature is unmeasurable without it,
  which is why it lands after F7-A at minimum.

## 5. Rollout

1. `enabled: false` — pure planner + tests, zero behaviour change. Ships first, reviewed alone.
2. `default_style: cross` but plan-derived — proves the plumbing with identical orders.
3. Paper, `passive_ladder`, one week — measure realised vs mid across legs (needs F7-B).
4. Live, one strategy family first.

## 6. Acceptance criteria (falsifiable)

- **A1** `enabled: false` produces orders identical to HEAD for all four structure families (assert on
  the `BrokerOrder` payloads, not on a proxy).
- **A2** A protection leg is never submitted with `entry_style != 'cross'`.
- **A3** With a forced 3× spread, a premium ladder abandons at the edge budget and `on_unhedged`
  executes: the structure ends either fully flat or fully booked — never short a wing alone.
- **A4** A partially filled premium leg is never amended; the residual is a new place or an abandon.
- **A5** Kill switch engaged during escalation aborts before the next place; the journal shows the
  abort reason and the position state after unwind.
- **A6** Realised slippage is recorded per leg and the sum reconciles with the structure's modelled
  cost within a stated tolerance.

## 7. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Passive short options leave a structure unhedged longer | Protection legs cross first, and wings always lead — the unhedged window is bounded by the ladder timeouts |
| Cancel/replace races create duplicate orders | Deterministic client order ids + F3's ledger: a cancel is confirmed before a replace is sent |
| Bad tuning gives away more than it saves | Edge budget is a hard cap in ₹, not a percentage of hope; `enabled: false` is the revert |
| Paper fills flatter the ladder | Paper uses the same policy and the same fee model; A/B measured on salsa, not assumed |

## 8. Alternatives considered and rejected

- **Limit-at-mid for everything.** Cheapest on paper, worst on risk: wings that do not fill are an
  unhedged short. Rejected by invariant 1.
- **Amend the resting order.** Simpler code, but it changes the plan under the fills. Rejected by
  invariant 4.
- **Per-leg edge budget.** Two legs each "within budget" can together blow the structure's economics.
  Rejected in favour of one budget per structure.

## 9. Decisions the reviewer is asked to make

1. **Default for `on_unhedged`**: unwind (lose the protection premium twice) or hold the defined-risk
   structure deliberately? I lean `unwind` for credit structures and `hold` for structures whose
   `max_loss_inr` is already declared (ADR-01) — but this is a risk-appetite call, not a technical one.
2. **`edge_budget_pct_of_credit: 15`** — is spending 15% of gross credit on slippage acceptable at
   launch?
3. Should the ladder ever apply to protection legs in a **low-vol, cheap-wing** regime? I say never;
   confirm.

## 10. Out of scope

- Smart order types, icebergs, queue-position modelling.
- Any options backtest. Measurement is paper-forward plus F7 evidence.
- Multi-broker routing.
