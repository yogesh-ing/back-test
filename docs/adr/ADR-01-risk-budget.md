# ADR-01 — Unify pre-trade risk into one budget, and make the paper broker honest

**Status:** proposed · **Date:** 2026-11-28 · **Owner:** execution/risk
**Backlog:** B1.1 (absorbs G1, E1, G7) · **Supersedes:** nothing · **Blocks:** F5 (ExposureGovernor), F6

---

## 1. Context

There are **three** pre-trade risk mechanisms, and they disagree.

| Mechanism | Where | Rulebook | Knows about |
|---|---|---|---|
| `PreTradeRiskGate.check_opening()` | `options/execution_gate.py:210`, called from `options_bridge.py:760` | `config/risk_limits.yaml` via `load_risk_limits()` | kill switch, entitlement, per-runner lots, **per-trade max loss** (uses declared `max_loss_inr`), order value |
| `PreTradeRiskCheck` | `options/margin.py:260`, called **only** from `web/options_api.py:452` | hardcoded defaults (`max_margin=20L`, `max_positions=20`, `capital=10L`) | margin, position count, per-trade %, single-position % |
| Paper broker cash check | `options/paper_trading.py` (~`:1018`) | none | `net_cost + fees > available_cash` |

Consequences, all verified:

1. **Different rules for the same act.** A manual UI order is judged by `PreTradeRiskCheck`'s hardcoded ₹20 L/20-position/₹10 L numbers; an engine order is judged by the YAML rulebook. One can pass what the other refuses, and neither knows the other exists.
2. **Nothing is cumulative.** `check_opening` judges one structure at a time. Ten concurrent condors are each legal: ₹2,25,000 of worst case against a ₹25,000 per-trade ceiling.
3. **The paper broker cannot see declared risk.** `execute_structure()` accepts a `TradeIntent`, and `TradeIntent` has no `max_loss_inr` field (`strategy/intent.py:132-172`). Only `net_cost` is checked, and a credit has a *negative* net cost — so a credit entry passes regardless of capital. `total_margin_used` (`paper_trading.py:1775`) is a sell-side notional sum with no credit for bought wings: it reports ~₹1,05,000 for a structure that risks ₹22,500.
4. **Undefined-risk structures look identical to defined ones.** `is_defined_risk` exists on the builders (`MultiLegStructure.is_defined_risk = True`, `ShortStraddle.is_defined_risk = False`) but never reaches the risk path.

The per-trade cap is real and works. The gap is **aggregation, consistency and honesty of the numbers**, not the absence of a gate.

---

## 2. Decision

Introduce **one** `RiskBudget` service, used by every path that can open a structure, and make risk a **property stored on the position** rather than a counter that can drift.

### 2.1 The budget is derived from the book, never accumulated

Every open structure carries two new fields:

```python
# options/paper_trading.py — the structure record (~:385)
declared_max_loss_inr: float | None = None   # from the plugin's ExitPlan
is_defined_risk: bool = True                 # from the builder
```

`RiskBudget.open_risk()` **sums the open book**. There is no `_used` counter to desynchronise: a
structure that fails to close still counts, a restart reconstructs the number from persisted
structures, and a bug can only mis-sum a list, never silently leak a reservation.

### 2.2 Rulebook additions (`config/risk_limits.yaml`)

```yaml
per_trade_max_loss_inr: 25000          # unchanged
portfolio:
  max_loss_in_flight_inr: 150000       # ~6 defined-risk structures at ₹22.5k
  max_structures_per_expiry: 4
  pools:
    defined_risk_pct: 100              # of max_loss_in_flight_inr
    undefined_risk_pct: 40             # naked straddle/strangle/theta get their own, smaller pool
```

**Trap to respect:** `risk_limits.py:49` validates top-level keys against a frozenset
(`_TOP_LEVEL_KEYS`). Adding `portfolio:` without extending that set makes `load_risk_limits()` raise
— i.e. every option runner refuses to spawn. Extend `_TOP_LEVEL_KEYS` and `RiskLimits` **first**, in
the same commit as the YAML, or the gate fails closed on a correct file.

### 2.3 Reservation rule

| Structure | Reserved |
|---|---|
| `is_defined_risk` and `declared_max_loss_inr` present | `declared_max_loss_inr` — the **whole-structure** total, which already includes its lots (the bridge scales it when quantity > 1). Reserving `× quantity` again would double-count. |
| `is_defined_risk` but no declared loss | **refuse** (`RISK_UNATTRIBUTED`) — a defined-risk structure without a number is a bug, not a guess |
| `is_defined_risk == False` | per-leg margin from `MarginCalculator`, charged to the **undefined pool** |

Cash sufficiency for debits and fees stays as a **separate hard floor** in the broker, unchanged and
never bypassed by the budget.

### 2.4 One entry point, three callers

```python
# options/risk_budget.py (new)
class RiskBudget:
    def check_opening(self, *, structure_type, underlying, expiry, quantity,
                      declared_max_loss_inr, is_defined_risk, order_value_inr) -> Reservation
    def summarise(self) -> dict            # for the UI/API: pool used, remaining, per-expiry counts
```

| Caller | Change |
|---|---|
| `PreTradeRiskGate.check_opening` (`execution_gate.py:210`) | keep the per-trade checks; delegate the cumulative check to `RiskBudget` so ordering is: kill switch → entitlement → per-trade → **portfolio** |
| `web/options_api.py:452` | replace `PreTradeRiskCheck` with the same gate; delete the hardcoded defaults. **Same inputs must give the same verdict as the engine path** — that equality is a test, not a hope |
| `paper_trading.execute_structure` | record `declared_max_loss_inr` + `is_defined_risk` on the structure; `total_margin_used` sums reservations for capped structures and per-leg margin for the rest |
| `live_trading._validate_pretrade_margin` (`:356`) | add the same cumulative check before submission |

Wiring: `OptionsBridge(risk_gate=...)` is already injectable (`options_bridge.py:295`). The portfolio
manager constructs **one** `RiskBudget` per mode and passes it to every bridge; a process-level
registry keyed by mode is the default so existing construction sites keep working, and tests inject a
fake book.

### 2.5 Rollout — shadow first, because this decides whether money moves

`risk_budget.mode: shadow | enforce` (default `shadow` on merge).

In `shadow` the budget computes and **journals** the verdict it *would* have reached, while today's
behaviour is preserved for one paper week. Then flip to `enforce` in its own commit. This is the
cheapest insurance against a gate that refuses everything on day one — and it gives the calibration
data for the ₹1.5 L default.

---

## 3. Consequences

**Good**

- One rulebook, one verdict, both paths — the UI/engine divergence disappears.
- Risk becomes cumulative and per-expiry, which is the whole point of F5.
- Paper capital becomes a real constraint for the first time; results stop being unfalsifiable.
- A restart reconstructs risk from the book. No state to lose.
- Undefined-risk structures are visibly different from capped ones (G7) rather than equal.

**Costs / risks**

- Touches the path that autorises real money. Mitigated by shadow mode + the existing rollback suite.
- Persistence schema grows two scalar fields; legacy rows (opened before this change) have
  `declared_max_loss_inr = None`. Handling: treat as **undefined-risk** (conservative), log
  `RISK_LEGACY_UNATTRIBUTED`, never crash. A migration is not required — the fields default.
- Absolute ₹ budget does not scale with equity. Accepted deliberately: an auto-inflating budget
  before drawdown data exists (F7) is a foot-gun.

---

## 4. Alternatives considered

| Alternative | Why rejected |
|---|---|
| Keep per-trade only, add a global daily loss cap | Daily caps arrive *after* the loss by definition; the failure mode here is concurrency, not a bad day |
| Make `PreTradeRiskCheck` the single gate | Hardcoded defaults, no rulebook provenance, no declared-loss input |
| Reserve = SPAN/hedged margin from the broker | Broker-dependent, unavailable in paper, and the number we actually need (worst case) is already declared by the plugin |
| Percentage-of-equity budget | Inflates silently with P&L; revisit after F7 exists |
| Track reservations in a mutable counter | Drifts on partial closes/restarts; deriving from the book is self-correcting |

---

## 5. Migration steps (ordered)

1. `risk_limits.py`: extend `_TOP_LEVEL_KEYS` + `RiskLimits` with the `portfolio` block and pools; keep fail-closed validation; add `config/risk_limits.yaml` keys. *(Loader tests first — the file must not reject its own rulebook.)*
2. Add `declared_max_loss_inr` + `is_defined_risk` to the structure record and to `StructurePersistence` round-trip; populate from the intent at booking.
3. New `options/risk_budget.py` with `Reservation`, `Book` protocol (`iter_open_risk()`), `check_opening`, `summarise`; paper broker and live broker adapt to the protocol.
4. Make `total_margin_used` reservation-based for capped structures.
5. Wire `PreTradeRiskGate` → `RiskBudget`; wire `web/options_api.py` to the same gate; delete `PreTradeRiskCheck` (and its tests, or repoint them).
6. Journal verdicts; ship in `shadow`. One paper week of data → choose the default → `enforce`.

---

## 6. Acceptance tests

| # | Test | Proves |
|---|---|---|
| 1 | 7th defined-risk structure refused when the pool is exhausted, with the cap named in the error | Aggregation works |
| 2 | Closing one structure releases exactly its reservation (open another → allowed) | No ratchet |
| 3 | Same inputs via the UI path and the bridge produce the identical verdict | The divergence is gone |
| 4 | A credit structure is refused when its `declared_max_loss_inr` × qty exceeds the remaining pool | G1 fixed for credits |
| 5 | `total_margin_used` equals the summed reservations for capped structures (asserted against a hand-computed number) | The number stops lying |
| 6 | Legacy structure with `declared_max_loss_inr=None` is charged to the undefined pool and logged, never crashes | Restart safety |
| 7 | `shadow` mode: 10 racing structures all open, and 10 refusal rows are journalled | Rollout is safe |
| 8 | Kill switch precedes everything (refused even when the budget has room) | Ordering |
| 9 | The 8 existing rollback tests pass unchanged | No regression in atomicity |

---

## 7. Landing log

| Step | Status | Notes |
|---|---|---|
| 1. Rulebook (`PortfolioBudget`, `portfolio:` block, loader) | ✅ landed | 16 tests. Found: a bare `mode: off` in YAML parses as boolean `false`, so the loader now maps `false → "off"` and **refuses** a bare `on` rather than guessing. |
| 2. Structure carries its risk (`declared_max_loss_inr`, `is_defined_risk`) | ✅ landed | `TradeIntent` gained both fields; all 7 builders tag `is_defined_risk=self.is_defined_risk`; the bridge attaches the ExitPlan figure scaled by quantity; `StructurePosition` records both; persistence round-trips them in the existing JSON column (**no migration**). 10 tests. |
| 3. `options/risk_budget.py` + broker adaptation | ✅ landed | `RiskBudget` with `open_risk()` / `check_opening()` / `summarise()`, derived from the book on every check (no counter). Three refusal reasons: `RISK_POOL_EXHAUSTED`, `RISK_EXPIRY_CONCENTRATION`, `RISK_UNATTRIBUTED`. Works for paper and live unchanged — both expose `get_open_structures()`, so `RiskBudget.from_broker()` is the only adapter. 18 tests, including the release-on-close (ratchet) case against a real broker. |
| 4. Reservation-based `total_margin_used` | ✅ landed | `margin_breakdown()` splits the number into `reserved` (declared worst-case loss of capped structures), `notional` (undefined-risk fallback, unchanged) and `unattributed` (a capped structure with no declared number — kept separate so the gap stays visible). `total_margin_used` is their sum. The API summary and the structure payload now expose the breakdown and the declared risk. 9 tests, including release on close. |
| 5. Wire the gate + the UI path, delete `PreTradeRiskCheck` | ✅ landed (one deviation, §7) | `PreTradeRiskGate` gained `attach_book()` and judges the aggregate wherever a caller states a risk context; the dashboard's manual path replaced its own rulebook with the same gate over the same book. 16 tests, including a fifth runner refused on a shared account and the dashboard refusing with the engine's code. `PreTradeRiskCheck` is deprecated, not deleted — it has direct unit tests and no production caller; deletion is deferred one release so the rollback suite stays honest. |
| 6. Shadow for a paper week → enforce | prerequisite landed, flight pending | The aggregation blocker from step 5 is fixed: `options/account_book.py` fans every runner's broker of one mode into a single account-wide book, the runner registers itself by `instance_id` (so a restart replaces its entry) and leaves the book on stop only when it holds nothing. 19 tests. What remains is calendar time, not code: run it in shadow for a paper week, read what it would have refused, then flip `portfolio.mode` to `enforce` in a reviewed diff. |

**Found while landing the step 6 prerequisite** (`account_book.py`):

1. **Structure ids are not unique across brokers.** Two brokers starting in the same second both mint
   `struct_<ts>_0001`, so the first fan-in — de-duplicated by `structure_id` — collapsed four real
   structures into one and the aggregate under-counted. Dedupe is now **broker identity only**. The
   same object in two brokers therefore counts twice: an over-count blocks a trade, an under-count
   permits one. Correctness of the id scheme is a separate (real) bug, not something the book should
   paper over.
2. **Weak references were the wrong default.** They look tidy — a discarded runner drops out — but a
   stopped runner holding an open position would vanish from the book while its risk stayed real. The
   book holds brokers strongly and removes them explicitly: on stop, only when flat.
3. **An empty book permits everything.** A caller that passed an account book without registering
   would have handed the gate a blind book. The bridge now registers its own broker whenever it is
   given one; the runner adds its `instance_id` key on top, so restarts replace rather than accumulate.

**Still not fixed, on purpose:** capital is per runner, so two runners can spend the same rupee. The
book aggregates *risk*; pooling *cash* is a separate change.

**Found while landing step 5** — three, and one of them shapes the rollout:

1. **The pre-intent gate call has no risk to declare.** The bridge's cheapest check runs before a
   `TradeIntent` exists, so it can supply no declared loss and no expiry. Judging the aggregate there
   refused *every* entry (`RISK_UNATTRIBUTED`). The rule is now explicit: the aggregate runs only when
   the caller states a risk context; the intent-level call inside `_execute` supplies all of it. The
   per-trade ceilings are unchanged in both places.
2. **Aggregation is per book, and runners do not share one.** A runner holds exactly one structure
   (`_has_open_structure()`), and each runner constructs its own paper broker, so four concurrent
   structures only exist when four runners share an account. The wiring is correct, but **enforce
   cannot bind across strategies until one paper account per mode is shared** — that is the real
   blocker for step 6, not the arithmetic. Recorded as a backlog item rather than hidden.
3. **Enforce mode requires a declared `max_loss_inr` in every strict ExitPlan.** A stop-only plan is
   priceable at the gate (`stop_loss_pct × premium`) but declares nothing on the booked structure, so
   it is `RISK_UNATTRIBUTED` and refused when enforcing. Pinned by a test
   (`test_a_stop_only_plan_is_refused_when_enforcing`) so the requirement is executable, not a comment.
   Follow-up: derive the declared figure from a priceable stop instead of demanding it in config.

**Found while landing step 4:** nothing broke, but the paper broker had no way to tell an orphan
position (present in the book, absent from every open structure) from a real one — the old loop over
`_positions` treated both alike. Orphans are now counted explicitly in the `notional` bucket, and a
rehydrated book therefore still reports margin.

**Found while landing step 3:** `Reservation.notes` was typed `tuple[str, ...]` but one call site
passed a bare parenthesised string — `notes=("text")` is a `str`, not a 1-tuple — so `as_dict()`
would have emitted a list of characters and any journal row built from it would have been nonsense.
`__post_init__` now normalises both `notes` and `reasons` from `str` to a 1-tuple, so the class
cannot be corrupted by that call-site mistake again.

**Found while landing step 2:** `OptionStructure` (the base class) never declared `is_defined_risk` at all — only `LongStraddle`, `ShortStraddle` and `MultiLegStructure` did. Tagging the seven `build()` sites therefore broke `LongCall`/`LongPut`/spreads with `AttributeError`, which the forward tests caught immediately. The base class now declares `is_defined_risk = True`, so the flag is part of the builder contract rather than an accident of three subclasses.

## 8. Open questions

- Do undefined-risk structures belong in this budget at all, or should they be blocked outright for live until F6 lands?
- `max_structures_per_expiry` keys on expiry only, or `(underlying, expiry)`? Leaning `(underlying, expiry)`.
- Should the budget reserve at *intent* time (before pricing) so a slow fill can't race past the cap? Yes when F1 lands — note it, don't build it.
- ~~Blocker for step 6: one shared paper account per mode.~~ **Landed** as
  `options/account_book.py` (a fan-in over each runner's broker). The DB alternative — summing
  `legs["risk"]` — remains available if runners ever span processes.
- Should structure ids become globally unique (`uuid4`)? Two brokers currently mint identical ids.
  Nothing depends on the collision today (the book keys on broker identity), but persistence does.
- Should a stop-based ExitPlan be *derived* into a declared figure (points × units, the number the
  bridge already computes for the per-trade ceiling) instead of refusing it when enforcing?
