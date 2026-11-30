# F6 — CircuitBreakers: implementation plan

**Status:** plan for architecture review · **Backlog:** F6 · **Effort:** M · **Risk:** low (entries only)
**Design record:** this document · **Depends on:** ADR-01 (risk budget, landed), F4 (thresholds, optional)
**Blocks:** nothing; it is the highest drawdown-per-line-of-code item in the backlog

---

## 1. Why

A daily loss cap arrives **after** the loss. Loss *velocity* — how fast the book is bleeding right
now — is the signature of a regime break, and it is measurable in minutes rather than in a closing
balance. Event windows (RBI, Fed, CPI, budget, expiry afternoon) are exactly when a 300-point wing is
not wide enough.

## 2. What exists today (verified)

| Fact | Where |
|---|---|
| A kill-switch boot posture exists (`kill_switch.engaged_on_boot`), blocking new entries | `config/risk_limits.yaml`, `PreTradeRiskGate.kill_switch_engaged` |
| Runners already surface why they are paused | `paper_runner.py:1764` `pause_reason`, set at `:2337`, `:2436` |
| Daily loss / drawdown caps live outside the rulebook (deliberately, to avoid two truths) | `GlobalRiskConfig`, `config/forward_testing.yaml` |
| No velocity measure, no event calendar | grep `loss_velocity`, `event_calendar` → nothing; `config/` has no `events.yaml` |

## 3. Proposed design

Two independent breakers, both **entry-only**. Neither may close a position; closing is F8's job and is
an operator decision.

### 3.1 `LossVelocity`

Rolling windows over mark-to-market deltas: 5 / 15 / 60 minutes. A breach halts **new entries** for a
cooldown and raises an alert with the window, the measured velocity, the threshold, and the marks used.

- Measured on **realised + unrealised** deltas from the mark series that already exists
  (`StructurePosition.last_mark_net_pnl`, `mark_ts`), not on capital.
- **Staleness guard first:** if marks are older than the existing freshness SLA, the breaker reports
  `UNMEASURED` and refuses to make a claim. Measuring velocity on stale marks produces fake breaches,
  and a breaker that cries wolf gets disabled by the operator — which is worse than no breaker.
- **Confirm before firing:** `consecutive_breaches: 3` observations above threshold (one per mark
  cycle). Flapping burns credibility faster than it saves money.
- **Cooldown re-arm:** after firing, entries stay blocked for `cooldown_seconds` (default 900) *and*
  until one full window measures below `rearm_threshold` (default 50% of the fire threshold).

### 3.2 `EventCalendar`

`config/events.yaml` — static, version-controlled, reviewable:

```yaml
events:
  - date: 2026-12-05
    window: ["09:00", "10:00"]      # IST wall clock
    label: RBI policy
    severity: high
    action: block                   # block | halve | warn
  - recurring: monthly_expiry       # a session property, not a timestamp
    window: ["14:30", "15:30"]
    action: halve
```

- Resolved against the **market clock**, IST wall time, with the same helpers the entry window uses.
- `block` refuses entries with reason `EVENT_WINDOW_BLOCKED`; `halve` reduces permitted lots by half
  (refused, never silently clamped, if the size then violates a ceiling); `warn` records only.
- Expiry is a **session property**: `monthly_expiry` must resolve from the calendar object, not from a
  timestamp comparison.

### 3.3 Visibility

Breaker state surfaces through the existing `pause_reason` machinery and an alert — no new UI this
cycle. Every refusal carries a stable reason code so a soak can count them:
`LOSS_VELOCITY_HALT`, `EVENT_WINDOW_BLOCKED`, `BREAKER_UNMEASURED`.

## 4. Configuration

```yaml
breakers:
  loss_velocity:
    enabled: false                 # shadow first: compute + alert, do not block
    windows_minutes: [5, 15, 60]
    threshold_inr: 30000           # per window, absolute rupees of MTM delta
    consecutive_breaches: 3
    cooldown_seconds: 900
    rearm_threshold_pct: 50
    stale_mark_seconds: 120        # beyond this => UNMEASURED, never a breach
  event_calendar:
    enabled: false
    path: config/events.yaml
```

## 5. Rollout

1. `LossVelocity` as a pure function + tests (no wiring).
2. `EventCalendar` loader + resolver + tests (pure; IST windows, expiry-session cases).
3. Wire both into the pre-trade gate as **shadow** (`enabled: false` computes and alerts only) — this is
   the same shadow-first rule ADR-01 used, for the same reason.
4. Flip to enforcing after a paper week where the alert volume is reviewed: a breaker that fires ten
   times a day is a threshold bug, not a regime.

## 6. Acceptance criteria (falsifiable)

- **A1** A synthetic 15-minute loss above threshold halts entries after `consecutive_breaches`
  observations, records the reason, and names the window and the marks used.
- **A2** With `max_marks_age > stale_mark_seconds`, the breaker reports `UNMEASURED` and does **not**
  fire — pinned by a test, because this is the failure mode that discredits breakers.
- **A3** No breaker can fire twice inside one minute, and re-arming requires both the cooldown and a
  below-threshold reading.
- **A4** A calendar `block` prevents entry inside its window and changes nothing outside it; a
  `monthly_expiry` rule resolves on the expiry session, including when expiry moves.
- **A5** Neither breaker closes, alters, or cancels an existing position (assert the structure count and
  legs are untouched).
- **A6** Breaker reasons appear in the same coded vocabulary the soak counts, and every fire produces
  exactly one alert.

## 7. Risks and mitigations

| Risk | Mitigation |
|---|---|
| False positives train the operator to ignore it | staleness guard, confirmation count, cooldown, shadow soak before enforcing |
| Breaker fights ADR-01 budget and produces confusing double refusals | one refusal per attempt, first-failing-first-reported, both codes recorded in evidence (F7-A) |
| Someone wires a breaker to close positions "just this once" | invariant A5 is a test; flattening is F8 with an operator in the loop |
| Calendar rot (dates never updated) | monthly_expiry is computed, not typed; ad-hoc dates are reviewed in a diff like any other policy |

## 8. Alternatives considered and rejected

- **Percentage-of-capital velocity thresholds.** Capital varies per runner, so the same market move
  fires differently per strategy. Absolute rupees per window is comparable and explainable.
- **One 60-minute window only.** Too slow: a fast break is over before the window fills.
- **Auto-flatten on breach.** Converts a measurement error into a trade. Rejected outright.

## 9. Decisions the reviewer is asked to make

1. **Initial thresholds** (`threshold_inr: 30000` over 5 minutes on a ₹1.5L budget) — is that the right
   multiple of the ADR-01 budget for launch?
2. **Who can clear a halt** — operator action, automatic after cooldown, or both? I lean: automatic
   re-arm only when the measurement says so, with an operator override that is journalled.
3. **Should `halve` exist at all**, or is the choice only block/warn? Halving is a third behaviour with
   its own edge cases (rounding, lot minimums, ceiling interaction); it may not be worth it.
4. **Event calendar ownership** — who updates the ad-hoc dates, and is a stale calendar itself an alert?

## 10. Out of scope

- Closing positions on a breaker (F8).
- Live economic-calendar feeds; static YAML only this cycle.
- Per-instrument thresholds (one set for the account; revisit with F7 outcome data).
