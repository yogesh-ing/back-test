# ADR-02 — Refuse entries into a chain we don't trust

**Status:** proposed · **Date:** 2026-11-28 · **Owner:** execution
**Backlog:** B1.2 (F2) · **Depends on:** nothing · **Enables:** F1 (passive posting needs a trustworthy book)

---

## 1. Context

The platform already knows how to judge a chain — but only for research.

`options/chain_filter.py::screen_chain_rows()` rejects, with evidence logged to
`data/chain_rejected.log`:

- **put-call parity** — CE/PE at one strike imply a forward that disagrees with spot by more than
  `parity_mult × spread` (default 2×);
- **LTP off the book** — last trade outside `[bid, ask]` beyond `ltp_tolerance` (default 5%);
- **impossible IV** — negative or > 200%.

Its only caller is `options/chain_history.py:33` — the capture writer. **Execution never asks.**

Meanwhile, at execution:

- paper broker refuses only `fill_price <= 0` (a missing penny), nothing about quality;
- live `_prepare_broker_order` (`live_trading.py:1078`) prices **at ask for BUY and bid for SELL**
  whenever a quote exists — i.e. it always crosses, and happily crosses a 40-point spread;
- nothing checks quote **age** or **spread width**.

This is not theoretical: the 2026-11-08 junk-ask incident (`docs/OPTION-JUNK-ASK-INCIDENT-2026-11-08.md`)
is the case of an execution pricing off a print the book could not vouch for. For a 4-leg seller, one
junk wing quote can turn a defined-risk structure into an undefined one at the moment of entry.

---

## 2. Decision

Ship a **pure** chain-quality gate, reuse the research predicates, and call it at the two points
where a price becomes a fill — **not** as a quote-provider proxy.

### 2.1 Why not a proxy

The quote provider is a duck-typed object with several surfaces — `get_quote`, `get_quotes_bulk`,
`register_chain`, `subscribe_tokens_ws` (`options_bridge.py:2852`, `:382`, `live_trading.py:306`).
A wrapper that only implements `get_quote` silently breaks chain materialisation and WS
subscription — the bridge already fails closed with *"exposes no chain surface"* (`:2793`). A
transparent proxy that forwards everything gates nothing; one that forwards selectively is a
maintenance trap. A pure function at two call sites has neither failure mode.

### 2.2 Shape

```python
# options/chain_quality.py (new)
@dataclass(frozen=True)
class LegQuality:
    token: str
    leg_index: int
    status: str            # PASS | WARN | REFUSE
    spread_points: float | None
    spread_pct_of_premium: float | None
    age_ms: int | None
    reasons: tuple[str, ...]

@dataclass(frozen=True)
class Verdict:
    allowed: bool
    mode: str                       # off | shadow | enforce
    reasons: tuple[str, ...]        # structure-level
    legs: tuple[LegQuality, ...]
    def as_dict(self) -> dict: ...

def evaluate(quotes, legs, *, now, config, mode) -> Verdict
```

Reasons are stable identifiers (`QUOTE_MISSING`, `QUOTE_STALE`, `BOOK_CROSSED`,
`SPREAD_TOO_WIDE`, `PARITY_BREACH`, `IV_IMPOSSIBLE`, `LTP_OFF_BOOK`) — they land in journals, alerts
and the UI, so they must not be prose.

### 2.3 Criteria (defaults, all configurable)

| Criterion | Threshold | Notes |
|---|---|---|
| Quote present and two-sided | bid > 0 and ask > 0 | a one-sided book is not a price |
| Book not crossed | `bid <= ask` | |
| Age | `<= max_age_ms` (2000) | needs the feed's own timestamp; unknown ⇒ **abstain**, not fresh |
| Spread | `<= max_spread_pct_of_premium` (25%) **or** `<= max_spread_points` (5) | wings are legitimately wide in % — the points floor prevents punishing cheap far wings |
| Parity | reuse `parity_mult` (2×) | per strike, from the two-sided chain |
| IV | reuse 0 < IV ≤ 200% | |
| LTP vs book | reuse `ltp_tolerance` (5%) | |

Structure-level rule: **REFUSE** if any *protection* leg (a BUY wing — the risk cap) is unusable;
**WARN** if only a premium leg is wide, and hand the verdict to F1 to decide style (post instead of
cross) rather than blocking the structure. A wing you cannot buy is an unhedged short in waiting.

### 2.4 Call sites

| Site | Timing | Action on REFUSE |
|---|---|---|
| `OptionsBridge._execute` (`:2802`), after the chain is materialised and contracts built (~`:2860`) | before any order exists | return `{"rejected": True, "code": "CHAIN_QUALITY", "reasons": [...]}`; nothing is submitted |
| `paper_trading.execute_structure` (`:899`), on the quotes it just priced | inside the atomic-entry path | raise `ChainQualityError` → existing rollback semantics: no positions, no cash, no fees |
| `live_trading._submit_leg` (optional, later) | last line of defence at order time | refuse the leg; the structure rolls back via the existing path |

### 2.5 Config and rollout

New file `config/chain_quality.yaml` — deliberately **not** in `risk_limits.yaml`, whose loader
validates a closed key set and refuses keys it does not own (`risk_limits.py:36-51`). This is an
execution filter, not a risk limit; separate file, separate owner.

```yaml
mode: shadow            # off | shadow | enforce
max_age_ms: 2000
max_spread_pct_of_premium: 25.0
max_spread_points: 5.0
parity_mult: 2.0
ltp_tolerance_pct: 5.0
warn_only_structures: []   # explicit, audited exceptions
```

Default on merge: **`shadow`**. It evaluates, journals every refusal it *would* have made, and
blocks nothing — a week of data (F7 stream A) tells us whether 25% is right for NIFTY wings before
we refuse a single legitimate entry.

---

## 3. Consequences

**Good**

- Execution reuses a screen that already has evidence logs and tests; we add spread/staleness only.
- One pure function, two call sites: no provider-proxy hazard, trivially unit-testable, no I/O.
- Refusals are attributable by reason code, so tuning is data-driven.
- Wings are protected specifically: the one leg whose failure makes a structure undefined.

**Costs / risks**

- **False refusals in thin markets.** Mitigated by shadow mode, the points floor, and WARN for
  premium legs. If NIFTY opens are consistently WARN, the threshold is wrong, not the market.
- Staleness needs a feed timestamp. Providers that don't supply one: abstain (no age check) and
  record `AGE_UNKNOWN` — never treat unknown as fresh.
- Duplicate logic risk with `chain_filter.py`: mitigated by *extracting* the predicates so both
  callers share one implementation rather than copying the checks.

---

## 4. Alternatives considered

| Alternative | Why rejected |
|---|---|
| Quote-provider proxy | Breaks `register_chain`/WS or gates nothing — see §2.1 |
| Extend `chain_filter.screen_chain_rows` and call it directly | Its input is capture *rows* (one-sided history), not a two-sided execution chain; coupling execution to the research row format is the wrong dependency direction |
| Put the thresholds in `risk_limits.yaml` | Loader owns a closed key set and enforces an overlap rule; chain quality is not a risk limit |
| Enforce immediately at merge | A brand-new filter with no observed outcomes is exactly how a system stops trading on a quiet morning |

---

## 5. Migration steps (ordered)

1. `chain_filter.py`: extract `parity_breach()`, `ltp_off_book()`, `iv_impossible()` as pure
   predicates over `(ce, pe, spot, bid, ask, config)`; `screen_chain_rows` keeps its behaviour by
   calling them (its tests must stay green untouched).
2. `options/chain_quality.py`: `LegQuality`, `Verdict`, `evaluate()`; config loader for
   `config/chain_quality.yaml` with fail-closed validation (same discipline as `risk_limits`).
3. Wire the bridge call site; return the coded rejection; extend `_DETERMINISTIC_ENTRY_REJECTIONS`
   so a persistent refusal halts rather than retries forever (that machinery already exists, `:786`).
4. Wire the paper broker call site with `ChainQualityError` and rollback semantics.
5. Journal every verdict (feeds F7 stream A).
6. Shadow for one paper week → set thresholds from observed data → `enforce`.

---

## 6. Acceptance tests

| # | Test | Proves |
|---|---|---|
| 1 | Missing/won't-quote leg ⇒ REFUSE, rollback snapshot unchanged (`_snapshot()` from the atomic suite) | No booking on bad data |
| 2 | Crossed book, wide spread, stale quote, parity breach, impossible IV — one fixture each, each names its reason code | Every criterion fires |
| 3 | Far wing with 30% spread but 2 points absolute ⇒ PASS (points floor) | Wings aren't punished for being cheap |
| 4 | Unusable **protection** leg ⇒ REFUSE; unusable **premium** leg ⇒ WARN but structure proceeds | The distinction that matters |
| 5 | `shadow` mode: identical inputs, structure opens, and the refusal row is journalled | Rollout is safe |
| 6 | `off` mode: behaviour byte-identical to today | Reversibility |
| 7 | Provider without a quote timestamp ⇒ `AGE_UNKNOWN`, no refusal | Abstain, don't guess |
| 8 | `screen_chain_rows` existing tests pass unchanged after the predicate extraction | No research regression |
| 9 | A persistent `CHAIN_QUALITY` rejection halts the runner instead of retrying every bar | No infinite retry loop |

---

## 7. Open questions

- Per-underlying thresholds? BANKNIFTY wings are wider in points; the points floor may need to be
  per-underlying.
- Should a WARN verdict feed F1's style decision (post passive instead of crossing) — agreed in
  principle, but that coupling lands with F1, not here.
- Do we screen the **whole chain** or only the legs we intend to trade? Whole-chain parity catches
  more, but at 4 legs we pay for strikes we never touch. Leaning: legs + their parity partners.
