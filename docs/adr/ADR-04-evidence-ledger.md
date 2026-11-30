# ADR-04 — Evidence, not vibes: every rupée of edge and every refusal attributable

**Status:** proposed — **plan only, no code** · **Date:** 2026-11-28 · **Owner:** platform
**Backlog:** B2.2 (F7, stream A first) · **Depends on:** nothing for A · **Enables:** F1 tuning, F5/F6 thresholds, live promotion as a decision

---

## 1. Context

The platform records events but not evidence.

Already present:

| Fact | Where |
|---|---|
| An append-only intent journal with 8 event kinds, incl. `DECIDED`, `REJECTED`, `UNCERTAIN`, `RECONCILED`, `HALTED` | `options/intent_journal.py:48-55`, table `option_intent_events` (`db/models.py:1269`) |
| Per-fill economics: `reference_price`, `slippage_bps`, `slippage_amount`, commission, exchange and regulatory fees | `fills` model (`db/models.py:522`) |
| Per-structure marks with timestamps, unrealised P&L, MTM failure counts | `StructurePosition`, `paper_trading.py` |
| A gate whose verdict is now a value with reasons and numbers (after ADR-01) | `RiskBudget.Reservation`, `execution_gate.py` |
| Slippage analytics — for **backtests** | `analytics/` |

What is missing, in the order it hurts:

1. **The decision is not persisted.** The gate's verdict — pool, reserved, reasons, chain quality,
   config hash — lives in memory (`risk_gate.last_reservation`) and dies with the process. "Why didn't
   it enter at 10:12?" is answerable today only by re-running the day and hoping it reproduces (G5).
2. **Fill quality is not per leg.** `fills` can hold slippage, but the options path never writes those
   columns; `on_leg_fill` mirrors a fill into the shared ledger for the Orders tab, not for analysis.
3. **There is no outcome record.** No MAE/MFE per structure, no exit attribution, so "was this
   structure a good idea" and "was the exit early" are indistinguishable.
4. **Nothing is versioned.** A result cannot be tied to the code and config that produced it.

## 2. Decision

Three streams, one writer, and a hard rule: **telemetry may never block, delay, or fail a trade.**

### 2.1 Stream A — decisions (ships first, alone)

One row per entry attempt, whether or not it traded:

```text
option_decisions (
  decision_id, intent_id, ts_utc, mode, strategy, structure_type, underlying, expiry,
  verdict ('allowed'|'refused'|'would_refuse'), reason_code, detail,
  pool, reserved_inr, pool_used_inr, pool_limit_inr,       -- the ADR-01 reservation
  observed (JSON: spot, chain quality, spread, dte, gate snapshot),
  config_sha256, code_rev, param_hash, latency_ms
)
```

- Written from the **one** place that decides (the pre-trade gate), so the row is the decision, not a
  copy of it. ADR-01 made the verdict a value exactly so this could be cheap.
- `reason_code` is the existing vocabulary (`RISK_POOL_EXHAUSTED`, `STRUCTURE_NOT_PERMITTED`, …), so a
  soak can count refusals without parsing prose.
- This absorbs **G5** and is the smallest useful thing in the whole backlog: a day's work, and it makes
  the shadow week that ADR-01 §7 step 6 depends on *readable*.

### 2.2 Stream B — fills (per leg, per structure)

- Per leg: contract, side, quantity, decision-time quote, modelled price, filled price, slippage in
  points **and** rupées, spread at decision, fees by bucket, fill latency, `modelled_vs_filled_bps`.
- Per structure: `edge_after_costs` = realised net of fees and slippage, plus the counterfactual
  "had it filled at the decision price".
- Sourced from `on_leg_fill` (`paper_trading.py`) and the live adapter's fill events, extending the
  existing `fills` columns rather than adding a parallel table.

### 2.3 Stream C — outcomes and attribution

- Per structure: MAE/MFE from the mark series already recorded, holding period, exit reason, and an
  attribution split — `theta / delta / vega / slippage / fees`.
- **The method is named and labelled.** Greeks decomposition is the primary method; "reprice on
  market" is kept as a validation cross-check, not a second published number. Attribution is an
  estimate and the table/API say so in the field names.

### 2.4 One writer, off the trading thread

`EvidenceWriter` with a bounded queue (default 10k rows), a single background thread, batched commits,
and a drop-and-count counter surfaced in the health payload. Public API is non-blocking and
swallows-and-counts every exception. A `NullWriter` no-op keeps tests and backtests honest.

Explicitly: if the writer's queue is full, the **trade still books** and the dropped count goes up.

### 2.5 Versioning is automatic

`code_rev` from git (short sha, `-dirty` suffix when the tree is dirty), `config_sha256` from the
existing rulebook stamp (`risk_limits.py` already computes `sha256`), `param_hash` over the resolved
strategy params. Hand-maintained versions rot; these do not.

### 2.6 Retention

Calendar-partitioned by day where the DB supports it (SQLite: one table + index on `ts_utc`, prune by
`ts_utc < now - retention_days`), `retention_days` default 90, and a JSONL export verb so evidence can
outlive the database. Unbounded telemetry is a disk-space outage waiting for a quiet quarter.

## 3. Landing plan

### B2.2.a — Stream A: the decision row *(1 slice, ships alone)*

- Table + migration; `EvidenceWriter` (queue + thread + drop counter); `NullWriter`.
- Hook at the pre-trade gate: after `_check_budget`, write one row — allowed, refused, or shadow
  would-refuse — including the full `Reservation` and the observed snapshot.
- **Merge gate:** a refused entry leaves a row whose `reason_code` matches the exception the caller saw;
  a shadow would-refuse is distinguishable from an enforce refusal; a writer that raises or hangs
  delays the trade by **zero** and the trade still books; `reason_code` counts reconcile with the
  soak's own counters.

### B2.2.b — Stream B: fill quality

- Extend `fills` population on the options path; per-leg slippage vs decision quote; per-structure
  aggregation; `edge_after_costs`.
- **Merge gate:** `edge_after_costs` reconciles to the broker's realised P&L for a paper session within
  a **stated** tolerance (fees and rounding named in the test), and the residual is printed, not
  absorbed.

### B2.2.c — Stream C: outcomes and attribution

- MAE/MFE from marks; exit reason; Greeks decomposition attribution with the estimate label.
- **Merge gate:** re-running one session twice produces byte-identical outcome rows (determinism),
  and attribution components sum to the realised P&L within the labelled tolerance.

### B2.2.d — Query surface

- `GET /api/options/evidence/decisions?since=…&reason=…` and a "why didn't it enter" view.
  Read-only; no UI work this cycle beyond an endpoint.

## 4. What this does not do

- No dashboards, no charts, no SQL console in the product.
- No ML, no parameter optimisation — this ADR is the *precondition* for judging those, not a licence
  to start them.
- No backtest integration: evidence is forward-test only (standing decision: no options backtest).
- No second writer, no write-behind cache that can reorder rows.

## 5. Open questions

- **Tables vs JSONL first.** Tables give queries and joins today; JSONL gives append-only durability and
  trivial shipping. Leaning tables + a JSONL export verb, because the queries are the point.
- **Attribution method.** Greeks decomposition vs reprice-on-market. Pick one as primary, label it, and
  validate against the other in a test rather than shipping two numbers.
- **Where does stream A hook when the budget is `off`?** Decisions must still be recorded — the gate is
  the hook, not the budget.
- **Do refusals from *outside* the gate** (structure whitelist, chain validity, entry window, DTE)
  record too? Leaning yes, same table, `reason_code` from their existing vocabulary — otherwise the
  most common refusals are the ones invisible in evidence.
