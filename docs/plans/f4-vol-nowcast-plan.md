# F4 — VolNowcast (intraday regime state): implementation plan

**Status:** plan for architecture review · **Backlog:** F4 · **Effort:** M · **Risk:** low
**Design record:** this document · **Depends on:** none hard · **Blocks:** F5 vol-targeted sizing, F6 thresholds

---

## 1. Why

For a premium seller the only edge measure that matters is **implied versus recent realised**. The
platform currently compares implied vol against a daily-bar volatility estimate that lags by weeks,
and asks a 200-day SMA to describe "trending" at 09:45.

That is not a small imprecision: `block_trending_market` is a gate axis that almost never fires,
because a 200-day SMA is almost never steep. The gate believes it has a regime defence; it has a
daily chart.

## 2. What exists today (verified)

| Fact | Where |
|---|---|
| Trend is `trend_factor(closes, window=200)` on daily closes | `intelligence/factors.py:104` |
| The regime gate exposes `block_trending_market` and a VIX range | `options/regime_gate.py`, `tests/test_regime_entry_gate.py` |
| Realised vol is a daily estimate; no intraday RV, no IV percentile | — (grep `intraday_rv`, `iv_percentile` → nothing) |

## 3. Proposed design

Two pure functions and two new factor inputs. Nothing here enforces; it produces state that other
features *may* consume.

### 3.1 `intraday_rv(bars, span=20) -> float | None`

- EWMA of squared log returns over **closed** 5-minute bars, annualised with the session's bar count.
- Returns `None` — an explicit abstention — when there are fewer than `min_bars` (default 3). The first
  fifteen minutes of a session are not a volatility estimate; they are three bars of noise.
- Overnight and weekend gaps are excluded from the return series, not clamped: annualising one gap jump
  is how an overnight move becomes a permanent "high vol regime".

### 3.2 `intraday_trend(bars, window=12) -> 'up' | 'down' | 'flat' | None`

The *measure* is the reviewer's decision (§9), but the shape is fixed: a value plus a confidence, and
`None` when it cannot be computed. Candidates, all implementable from closed bars:

| Measure | Why it might win | Why it might lose |
|---|---|---|
| Drift (slope of log price over N bars, normalised by RV) | one line, defensible, comparable across instruments | noisy on thin afternoons |
| ADX over intraday bars | familiar, thresholded | needs 14+ bars, so blind for the first hour |
| Range expansion vs RV | detects breaks, not directions | not a direction at all |

### 3.3 Factor inputs

```text
iv_vs_intraday_rv   = implied_vol_atm / intraday_rv      # >1 means premium is rich vs recent motion
iv_percentile       = rank(implied_vol_atm) over trailing 60 sessions
```

Both carry `source` metadata (which bars, which IV, which window) so an F7 decision row can name its
inputs. A factor without a source is a number nobody can audit.

### 3.4 Where it goes

- Factor set: two new keys, exposed to strategies.
- Regime gate: a **new** axis (`intraday_trend`) alongside the existing daily one. The daily factor
  stays — throwing it away would lose the slow context that is genuinely useful on a daily view.
- Sizing: F5 consumes `iv_percentile` — in shadow first, per ADR-01's rule that sizing follows evidence.

## 4. Configuration

```yaml
vol_nowcast:
  enabled: true                 # computed and exposed, consumed by nobody at first
  bar_seconds: 300
  rv_span: 20
  min_bars: 3
  trend_measure: drift          # drift | adx | range_expansion  (see §9)
  trend_window: 12
  iv_percentile_sessions: 60
  gate_uses_intraday_trend: false   # the switch that changes behaviour; ships false
```

## 5. Rollout

1. `intraday_rv` + tests — pure, no wiring.
2. `intraday_trend` + tests against synthetic fixtures (trending / choppy / opening noise).
3. Factor exposure with `gate_uses_intraday_trend: false` — numbers appear in the payload and the
   journal, nothing consumes them.
4. Disagreement report: daily factor vs intraday factor on the same sessions.
5. Flip `gate_uses_intraday_trend` only after that report exists and the reviewer has read it.

## 6. Acceptance criteria (falsifiable)

- **A1** Fewer than `min_bars` closed bars ⇒ `None`, never 0.0 (an abstention is not a low value).
- **A2** A synthetic trending fixture flips `intraday_trend` to `up`/`down` within `trend_window` bars;
  a synthetic chop fixture stays `flat`.
- **A3** An overnight gap does not raise `intraday_rv` beyond a stated factor relative to the prior
  session's close.
- **A4** Bar alignment: a bar whose close is in the future relative to the market clock is rejected, and
  the factor reports `None` rather than using a forming bar.
- **A5** With the flag false, every existing gate decision is unchanged (byte-identical decisions on a
  fixture session).

## 7. Risks and mitigations

| Risk | Mitigation |
|---|---|
| A nowcast that is wrong *and* trusted | Ships computing, not enforcing; the flag that enforces is separate and off |
| Thin-window noise read as regime | explicit `None` abstention, `min_bars`, confidence field |
| Timezone/DST mistakes on IST bars | reuse `MARKET-STATUS-SPEC` helpers; test with the DST-free IST market clock |
| Someone starts sizing on it before evidence | `gate_uses_intraday_trend` and F5's sizing flag are distinct, both default false |

## 8. Alternatives considered and rejected

- **Use the daily factor and just lower its window.** Recovers nothing: a 20-day SMA still says nothing
  about 09:45.
- **Compute RV from ticks.** More data, more stale-tick sensitivity, and the bars already exist. Rejected
  as premature.
- **Use broker-provided IV percentile.** No venue surface for it here; chain-implied IV already exists.

## 9. Decisions the reviewer is asked to make

1. **Which intraday trend measure is defensible as primary?** I lean drift-normalised-by-RV, because it
   needs no warm-up beyond `trend_window` and is directly comparable across NIFTY/BANKNIFTY. ADX is
   better known but blind for the first hour of the session.
2. **IV percentile window**: 60 sessions vs 20. 60 is more stable, 20 is more responsive; for *sizing*
   (F5) I lean 60.
3. **Should the regime gate's daily trend axis be retired** once the intraday axis proves itself, or do
   we keep both permanently as "fast" and "slow" context? I lean keep both, labelled.

## 10. Out of scope

- Any options backtest. Fixtures and shadow weeks only.
- Vol surface modelling, skew/smile fitting, term structure.
- Changing strategy parameters automatically from the nowcast.
