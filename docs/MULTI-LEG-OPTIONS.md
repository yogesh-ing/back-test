# Multi-Leg Options Strategies — Implementation Record

**Status:** implemented and green (paper). Live entitlement deliberately withheld.
**Date:** 2026-11-28 · **Branch:** `arena/f77b7a23-back-test` (base `fcf17ed`)
**Replaces (those files are deleted):** the `iron_condor_multileg_impl.md` V1.1 build spec, the
`iron_condor_multileg_spec.md` architect draft, and the 2026-11-28 multi-leg doc review.

This is the one document for the multi-leg work: what was built, why it was built that way,
how many plugins it produced, what is still blocked, and what the next person needs to know.

---

## 1. Scope — what is and is not in play

| Decision | Value | Why |
|---|---|---|
| Venue | **paper → live only** | Options backtesting is off the table by explicit decision. No structure here is validated on historical data. |
| Expiry | **single expiry per structure** | A calendar/diagonal needs two chains and roll logic; out of scope. |
| Legs | **2–4** | The builder enforces the range; nothing else may exceed it. |
| Geometry | **parameterised, never hardcoded** | Strikes are offsets from ATM resolved against the live chain. |
| Risk | **defined risk only** | Every plugin is `structure_capped: true`; the wings, not a stop-loss, cap the loss. |
| Entitlement | paper yes, **live no** | New structure names must be promoted deliberately, never by inheritance. |

---

## 2. Plugins implemented — **3**

| # | Plugin | Legs | Ratio | `structure` name | File |
|---|---|---|---|---|---|
| 1 | `iron_fly` | 4 | 1-1-1-1 | `iron_fly` | `plugins/strategies/iron_fly.py` |
| 2 | `iron_condor` | 4 | 1-1-1-1 | `iron_condor` | `plugins/strategies/iron_condor.py` |
| 3 | `broken_wing_butterfly` | **3** | **1-2-1** | `broken_wing_butterfly` | `plugins/strategies/broken_wing_butterfly.py` |

`multi_leg` is **not** a plugin — it is the generic registered builder name (`multi_leg`) that
takes any 2–4 leg plan. The strategy catalogue is now **24 strategies** including these three.

### Resolved geometry at ATM 25000 (verified by tests, not by reading code)

| Plugin | Parameters | Resolved legs | Worst case |
|---|---|---|---|
| `iron_fly` | defaults | SELL 25000 CE, SELL 25000 PE, BUY 25300 CE, BUY 24700 PE | 300 pts × 75 = **₹22,500** |
| `iron_fly` | `offset=50, wing=200` | 25050 / 24950 / 25250 / 24750 | 200 × 75 = ₹15,000 |
| `iron_condor` | `100 / 300` | SELL 25100 CE, SELL 24900 PE, BUY 25400 CE, BUY 24600 PE | ₹22,500 (declared ceiling) |
| `iron_condor` | `offset=0, wing=150` | collapses to a fly (by design) | — |
| `broken_wing_butterfly` | `body=100, wing=300, inner=0` | BUY 25000 CE ×1, SELL 25100 CE ×**2**, BUY 25400 CE ×1 | 200 × 75 = **₹15,000** |
| `broken_wing_butterfly` | `skew_side=put` | BUY 25000 PE, SELL 2× 24900 PE, BUY 24600 PE | same, mirrored |

Every plugin takes profit at **50 % of the collected credit**, squares off **2 days before expiry**,
and carries positionally.

---

## 3. The pieces, and what each one owns

| Piece | File | Owns |
|---|---|---|
| `LegPlan` | `src/backtest/options/structures.py` | One declared leg: side, option type, signed points **or** pct from ATM, per-leg snap, **per-leg quantity**. |
| `MultiLegStructure` | same | Resolves a 2–4 leg plan against a two-sided chain `{strike: {"CE": c, "PE": c}}`; refuses a planless build, a duplicate (side, strike), or a leg count outside 2–4. **Holds no geometry:** `create_structure("iron_fly").default_legs == ()`. |
| `_MULTI_LEG_STRUCTURES` | same | Registered names: `iron_fly`, `iron_condor`, `broken_wing_butterfly`, `multi_leg`. |
| Bridge `STRUCTURES` map | `src/backtest/forward/options_bridge.py` | Name → builder + `"BOTH"` (materialises the nested two-sided chain). |
| Leg plan transport | same | Plugin `build_opening_intent()` → dict with `legs` / `snap_policy` → `OptionsBridge.on_intent` → `_execute(..., legs=, snap_policy=)`. One channel, no globals. |
| `RegimeGate` | `src/backtest/strategy/regime_gate.py` | Entry-time **level** gate: VIX band, trend factor, IV/RV edge; modes `off` / `shadow` / `enforce`. |
| Atomic entry | `src/backtest/options/paper_trading.py` | `execute_structure()`: validate → price **all** legs → fees → margin → book. All legs or none. |
| Gates | `options/execution_gate.py`, `risk_limits.py`, `strategy/intent.py`, `config/risk_limits.yaml` | Vocabulary + paper entitlement per structure name. |
| Persistence | `src/backtest/options/persistence.py` | Stores the leg snapshot as JSON on the existing `trade_structures` row — **no migrations were needed** (`trade_structures` and `option_open_legs` already existed). |

### Test suite — 90 tests across the multi-leg work

| File | Tests | Holds |
|---|---|---|
| `tests/test_options_multi_leg_structures.py` | 30 | `LegPlan` / builder: offsets, pct, snapping, duplicates, leg bounds, ratios. |
| `tests/test_iron_fly_condor_wiring.py` | 11 | Params → intent → builder → paper broker contract; ceiling; entitlement. |
| `tests/test_multi_leg_atomic_entry.py` | 8 | **Rollback**: zero quote on any of the 4 legs, margin refusal, funded retry. |
| `tests/test_regime_entry_gate.py` | 29 | Gate axes, three modes, missing data, snapshot parsing, plugin integration. |
| `tests/test_broken_wing_butterfly_plugin.py` | 12 | 3-leg geometry, 1-2-1 quantity, refusals, paper booking of 4 lots. |

```
PYTHONPATH=src python3 -m pytest \
  tests/test_options_multi_leg_structures.py tests/test_iron_fly_condor_wiring.py \
  tests/test_multi_leg_atomic_entry.py tests/test_regime_entry_gate.py \
  tests/test_broken_wing_butterfly_plugin.py -q      # 90 passed
```

---

## 4. Rationale — why it looks like this

1. **The builder holds no geometry.** A structure name selects the audit label and the risk
   entitlement; the *strategy* declares the legs. This is why `iron_condor` could be rewritten from a
   naked-straddle approximation into a true 4-leg condor, and why a 3-leg plugin needed no engine
   change at all. A hardcoded ladder in the engine would have made both impossible.
2. **Per-leg `quantity`, not duplicate legs.** The 1-2-1 body is one leg with `quantity: 2`. The
   builder refuses two legs with the same (side, strike), so size can never be confused with
   structure — and fees, margin and the position book see one leg, not two.
3. **Defined risk only.** No naked leg ships. `structure_capped: true` plus a declared
   `max_loss_inr`; `broken_wing_butterfly` additionally refuses any geometry whose worst case
   exceeds the declared ceiling, so that number can never be an understatement.
4. **Atomic entry.** "All legs fill or none do" is a promise the paper broker keeps: `_snapshot()`
   (cash, fees, structures, positions) is unchanged after any refused leg or margin refusal. A
   half-booked structure is a position the strategy cannot see and cannot close.
5. **A level gate, not just a change alert.** The intelligence layer pauses on regime *changes*.
   Nothing fires when a structure is deployed into a market that was already hostile — nothing
   changed. The gate judges the level **at entry**, which is when the risk is actually taken.
6. **`shadow` exists because thresholds are guesses.** Calibrating "VIX 15–30" on real flow without
   losing trades has to be possible, so shadow mode records every refusal it *would* have made and
   blocks nothing.
7. **The trend factor, not ADX.** ADX does not exist anywhere in this codebase; the seven factors
   have no ADX. Inventing a second, differently-calibrated trend definition would have been worse
   than naming the axis honestly, so the parameter is `block_trending_market`.
8. **`peek_portfolio_manager()`, never `get_portfolio_manager()`.** Building a manager (feeds,
   restored state, booked capital) as a side effect of asking for a VIX number is a far bigger act
   than a gate should perform. `None` means "no feed", which is reported, not guessed.

### 4.9 What the V1.1 build spec asked for, and what actually shipped

The spec was written before the code existed. Most of it was unnecessary — the useful part of this
table is *why*, so the next person does not rebuild scaffolding that the builder already provides.

| Spec asked for | Shipped instead | Why |
|---|---|---|
| New `MultiLegOptionStrategy` base class (`strategy/multi_leg_base.py`) with per-structure classes | Geometry declared as **data**: `leg_plan()` on plugins subclassing the existing `ShortStrategyBase` | A structure is a list of offsets, not a class hierarchy. One builder + a data plan covers 2, 3 and 4 legs; a class per structure would have duplicated the same four offsets. |
| Migrations 025–027: `multi_leg_structures`, altered `trade_structures`, `option_open_legs` | **No migrations.** `trade_structures` and `option_open_legs` already exist; `StructurePersistence` stores the leg snapshot as JSON on the structure row | The DB already modelled structures with legs; a 3- or 4-leg structure persists exactly like a 2-leg one. |
| `OffsetSelector` class | Offsets are plugin params, resolved by `MultiLegStructure` against the live chain with `snap_policy` | Strike selection must be parameterised, not an engine policy — same reason nothing is hardcoded in the builder. |
| Combined (hedged/SPAN) margin | **Not implemented** — see blocker 9 | Paper charges cash-sufficiency on net cost; real hedged margin is a broker-model problem, not a builder one. |
| Phases 3–4 backtest integration | **Out of scope by decision** | Options backtesting was ruled out; paper → live only. |
| Entry-time regime gate (§B3a of the review) | Built as `src/backtest/strategy/regime_gate.py` | The spec never specified it; the review did, and it shipped as its own module so strategies opt in with parameters. |


---

## 5. Defects this work found and fixed

| Defect | Impact | Fix |
|---|---|---|
| Statutory fees accrued **before** the margin check | A refused entry permanently corrupted `total_equity` by fees never paid (₹49.20 measured) | Accrual moved after `available_cash -= net_cost + statutory_fees` |
| `iron_fly` / `multi_leg` missing from `RESEARCH_STRUCTURES` | Paper broker refused a structure the bridge and entitlement already allowed (`STRUCTURE_NOT_IN_V1`) | Names added |
| `abs(wing − (inner + body))` in the BWB guard | A far wing *inside* the body (a debit fly) measured as a broken wing | Helper is signed; a non-positive gap is refused |
| Module-scope `DirectionalOptions` import in `option_backtest_driver.py` | `/api/strategies` failed to load after the plugin was deleted | Lazy import inside `__init__` |

---

## 6. Blockers and open items

**Scope blockers (deliberate, not incidental)**

1. **No options backtest.** These structures have no historical validation and cannot get one under
   the current decision. Paper → live is the only path.
2. **Live entitlement withheld.** `config/risk_limits.yaml` `live:` lists none of the three names.
   Promotion is a separate, explicit act.
3. **No ADX.** The trend axis stands in for it. Adding real ADX is a data/indicator task, not a gate
   tweak — do not add an `adx_max` parameter before the indicator exists.

**Data limitations to expect in practice**

4. **IV/RV edge is usually unknown at deploy.** The factor needs open option legs carrying IV, so a
   flat book reports `unknown`. With `regime_require_data: false` (default) this is a *note*, not a
   filter; with it on, the strategy will refuse to open on a cold book. Pick deliberately.
5. **Gate thresholds are uncalibrated.** 15–30 VIX, `iv_rv_min_edge = 0.0`, `block_trending_market =
   true` are reasoned defaults, not measured ones. Run `shadow` first.

**Pre-existing breakage (not caused here, verified by stashing the diff)**

6. The deleted `backtest.strategies.option_directional` still breaks:
   `tests/test_options_spawn_ui.py` (6 failures, `unknown strategy: directional_options`),
   `tests/test_options_persistence.py::TestWritePath::test_close_structure_stamps_row`,
   `tests/test_strategy_conformance.py` (2), `option_backtest_driver.py` F821
   `SyntheticChainGenerator` (:894), `options_bridge.py` E501 ×3 (:3643/:3649/:3666 at HEAD).
   Because the spawn UI tests are down, **the UI spawn path for 3- and 4-leg structures is
   unverified** — that is the most important untested surface left.

**Gap that must close before live promotion**

7. **No combined (hedged/SPAN) margin.** `paper_trading.execute_structure()` checks cash sufficiency
   on net cost — which a credit structure passes trivially — and `total_margin_used` is documented as
   an *approximation*: the sum of sell-side notionals with no credit for the bought wings. A real
   broker charges a hedged condor roughly its max loss, so paper margin used will read far higher
   than reality, and the cash check proves nothing about a credit entry. Resolve this before any of
   these three names is promoted to `live:`.

**Not done on purpose**

8. `theta_harvest` was not migrated onto the multi-leg path; it keeps its own structure.
9. Rollback is proven against the paper broker, not against live partial-fill semantics.

---

## 7. Reference for the future

### 7.1 Add another multi-leg structure — the 8 registration points

A new name must be registered everywhere or it will fail at a different layer each time.

| # | Where | What to add |
|---|---|---|
| 1 | `plugins/strategies/<name>.py` | `opening_structure["structure"] = <name>`, `leg_plan()`, `build_opening_intent()` → `{legs, snap_policy}`, gate call |
| 2 | `options/structures.py` → `_MULTI_LEG_STRUCTURES` | `<name>` |
| 3 | `forward/options_bridge.py` → `STRUCTURES` | `<name>: (MultiLegStructure(name=<name>), "BOTH")` |
| 4 | `options/execution_gate.py` → `RESEARCH_STRUCTURES` | `<name>` (paper broker will refuse otherwise) |
| 5 | `risk_limits.py` → `_KNOWN_STRUCTURES` | `<name>` |
| 6 | `strategy/intent.py` → `_VALID_STRUCTURES` | `<name>` |
| 7 | `config/risk_limits.yaml` → **paper only** | `<name>` under `paper:`; never under `live:` by default |
| 8 | `diary/graduation.py`, `playbooks/models.py` | Taxonomy lists (audit/playbook vocabulary) |

Then: a plugin test file mirroring `tests/test_broken_wing_butterfly_plugin.py` (registration,
default geometry, parameterised geometry, refusals, declared risk, paper booking), plus a line in
`test_iron_fly_condor_wiring.py`-style wiring coverage if the transport changes.

### 7.2 Invariants to keep

- `create_structure("<any multi-leg name>").default_legs == ()` — geometry belongs to the strategy.
- A plugin may **not** import `backtest.options.*` (`FORBIDDEN_IMPORTS`); the leg plan is plain data.
- Every plugin declares `structure_capped: true` and a `max_loss_inr` the parameter bounds cannot
  exceed; the default geometry is **22,500** ceilings (300 pts × 75, the largest index lot here).
- Multi-leg names use the two-sided `"BOTH"` chain; the flat chain cannot hold both sides at one strike.
- `snap_policy='outer'` keeps a wing at or beyond the declared width — a wing is never tightened
  toward the body to make a structure fill.
- Atomic entry: nothing is booked, charged or accrued unless every leg prices and the margin passes.

### 7.3 Numbers worth remembering

| Quantity | Value |
|---|---|
| Iron fly / condor / BWB default ceilings | ₹22,500 (300 pts × 75) |
| BWB default actual worst case | ₹15,000 (200 pts × 75) |
| Iron fly opens as | **net credit** (`total_entry_cost < 0`, cash rises) |
| Margin-refusal tests must use | a **debit** structure (`LongStraddle`) — a credit can never fail the cash check |
| Multi-leg test suite | 90 tests |
| Strategy catalogue | 24 |
| Fee/fee-timing regression | `tests/test_multi_leg_atomic_entry.py` |

### 7.4 Where to look first when something breaks

| Symptom | First stop |
|---|---|
| `STRUCTURE_NOT_IN_V1: '<name>'` | `options/execution_gate.py::RESEARCH_STRUCTURES` |
| `Unknown structure_type` | `options/structures.py::_MULTI_LEG_STRUCTURES` + bridge `STRUCTURES` |
| `no leg plan — declare 'legs'` | Plugin's `build_opening_intent` did not attach `legs` |
| Strategy never opens | `strategy.last_regime_decision` — it records mode, reasons, notes, observed levels for every attempt |
| Entry "succeeds" with no structure | `paper_trading.execute_structure()` — check the margin path, then the fee accrual ordering |
