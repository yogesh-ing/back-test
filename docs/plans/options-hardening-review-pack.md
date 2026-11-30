# Plan pack — options forward-testing hardening

**Purpose:** everything an architect needs to review the backlog in one place, ordered, with the
decisions that need a signature called out explicitly.

**Scope:** the eight features in [`docs/IMPROVEMENT-BACKLOG.md`](../IMPROVEMENT-BACKLOG.md), plus the
supporting chores. No options backtest anywhere in this pack (standing decision).

**How this is organised:** the *design* of anything that touches the order path is an ADR, because it
needs a decision record that outlives the implementation. The *plan* — slices, gates, rollout, effort —
lives here or in the ADR's landing section. Where both exist, this pack links; it does not paraphrase.

---

## Read in this order

| # | Feature | Document | Status | Effort | Risk |
|---|---|---|---|---|---|
| 1 | **F5** ExposureGovernor | [ADR-01](../adr/ADR-01-risk-budget.md) | **landed** (shadow, steps 1–5) | M | low |
| 2 | **F2** ChainQualityGate | [ADR-02](../adr/ADR-02-chain-quality-gate.md) | proposed, unbuilt | S | low |
| 3 | **F7-A** EvidenceLedger — decisions | [ADR-04](../adr/ADR-04-evidence-ledger.md) | proposed, unbuilt | S (A), M/L (all) | low |
| 4 | **F3** OrderLifecycle | [ADR-03](../adr/ADR-03-order-lifecycle.md) | **in progress** — 2 of 4 slices built | L | medium |
| 5 | **F8** FlattenDrill | [F8 plan](f8-flatten-drill-plan.md) | proposed, unbuilt | M | medium |
| 6 | **F1** ExecutionSequencer | [F1 plan](f1-execution-sequencer-plan.md) | proposed, unbuilt | L | medium |
| 7 | **F6** CircuitBreakers | [F6 plan](f6-circuit-breakers-plan.md) | proposed, unbuilt | M | low |
| 8 | **F4** VolNowcast | [F4 plan](f4-vol-nowcast-plan.md) | proposed, unbuilt | M | low |

Ordering rationale: F2 and F7-A are small and make everything else measurable or safer; F3 is the
foundation F1 and F8 stand on; F1 and F8 are quality and safety respectively; F6 and F4 are guards
that need truthful numbers to guard.

## What is already built (so review does not re-litigate it)

| Commit | What |
|---|---|
| `405beb9` | ADR-01: cumulative risk budget, wired, shadow mode; one gate for engine + dashboard; account-wide book |
| `db4cc44` | Broker `get_positions()` surface (B2.1.a) |
| `26b613e` | Reconciliation classifier: matched / discrepancy / unverified (B2.1.b-1) |
| `66c14f4` | Quarantine store + migration 021 (B2.1.b-2) |

Still unbuilt in F3: the boot/reconnect/timer wiring, the order ledger query surface, and the 4-leg
live acceptance.

---

## The decisions being asked for

Ranked by how much they constrain everything else. Each has a pointer; each is a real fork, not a
formality.

### Authority and risk appetite

1. **May the kill switch flatten automatically, or must a human always initiate a flatten?**
   → [F8 §9.2](f8-flatten-drill-plan.md). I propose *human only*. This is the largest authority decision in
   the pack.
2. **When a premium leg cannot be filled and the protection legs already are, unwind them or hold the
   defined-risk structure?** → [F1 §9.1](f1-execution-sequencer-plan.md). I propose *unwind for credit
   structures, hold where `max_loss_inr` is declared*.
3. **Who may clear a velocity halt** — automatic re-arm on measurement, operator override, or both?
   → [F6 §9.2](f6-circuit-breakers-plan.md).

### Numbers to sign off

4. **Edge budget: 15% of gross credit** for execution slippage → [F1 §9.2](f1-execution-sequencer-plan.md).
5. **Velocity threshold: ₹30,000 over 5 minutes** against a ₹1,50,000 budget → [F6 §9.1](f6-circuit-breakers-plan.md).
6. **Risk pool sizing already shipped in shadow**: ₹1,50,000 in flight, 4 structures per expiry,
   defined/undefined 100%/40% → [ADR-01 §2.2](../adr/ADR-01-risk-budget.md). Enforce requires a
   declared `max_loss_inr` on every strict ExitPlan (ADR-01 §7).

### Method calls

7. **Intraday trend measure**: drift-normalised-by-RV, ADX, or range expansion → [F4 §9.1](f4-vol-nowcast-plan.md).
8. **Attribution method**: Greeks decomposition as primary with reprice-on-market as validation, or the
   reverse → [ADR-04 §5](../adr/ADR-04-evidence-ledger.md).
9. **Evidence storage**: tables first with a JSONL export, or JSONL primary → [ADR-04 §5](../adr/ADR-04-evidence-ledger.md).

### Scope calls

10. **Is `halve` worth having** in the event calendar, or block/warn only → [F6 §9.3](f6-circuit-breakers-plan.md).
11. **`PreTradeRiskCheck` deletion** — deprecated, zero production callers, still unit-tested;
    remove now or after the shadow week → ADR-01 §7.
12. **Structure ids are not globally unique** across brokers; move to `uuid4`? → ADR-01 §8, ADR-03.

---

## Cross-cutting rules this pack assumes

These are already settled and applied throughout; a reviewer should reject anything that violates them.

- **Shadow before enforce.** Every feature that can refuse a trade computes and reports first. Flipping
  to enforcing is a reviewed diff, never a UI action.
- **Telemetry never blocks a trade.** Evidence (F7) is a bounded queue with drop-and-count; it cannot
  delay or fail an order.
- **Refusals are values with codes.** One vocabulary across engine, dashboard and journal
  (`RISK_POOL_EXHAUSTED`, `STRUCTURE_NOT_PERMITTED`, …), so a soak can count them.
- **Never repair a mismatch automatically.** Reconciliation and quarantine report; only a named human
  resolves.
- **One writer per truth.** No parallel order ledger, no second rulebook, no second quarantine.
- **No options backtest.** Deterministic replay and paper sessions only.

## Dependency map

```text
ADR-01 (F5, landed, shadow) ──► enforce after a paper week
F2  (independent)            ──► S
F7-A ──► F1 (tuning), F5/F6 (thresholds), promotion decisions
F3   ──► F1 (cancel/confirm), F8 (reconciliation after flatten)
F8   ──► needs F3 for verified flatness
F4   ──► F5 sizing, F6 thresholds (both optional)
```

## Review checklist (for the architect)

For each plan, the questions worth asking in order:

1. Does it **fail closed** — refusal, abstention, or `UNVERIFIED` rather than a plausible default?
2. Is the **revert** a single config value, and is the default behaviour unchanged?
3. Is every claim about existing code **verifiable** (file:line), or is it folklore?
4. Would the acceptance criteria **fail** if the feature were broken? (If a test cannot fail, it is not
   a gate.)
5. Does it add a **second source of truth** — a parallel ledger, a second rulebook, a duplicate cache?
6. Is the failure mode **louder than the success**? (An unclosed structure must alert; a closed one need
   not.)
