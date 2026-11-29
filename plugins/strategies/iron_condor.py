"""IronCondor — 4-leg, defined-risk, single-expiry premium sale.

Sell an OTM strangle and buy a wing beyond each sold strike. The sold legs
earn the credit; the bought wings cap the loss at ``wing_width_points`` per
unit. This replaces the previous short-straddle *approximation*, which carried
undefined tail risk behind a stop-loss.

Geometry is **parameterised**: strikes come from ``short_offset_points``
(default 100 — sold OTM) and ``wing_width_points`` (default 300), declared in
``opening_structure["legs"]`` at intent time. Nothing is hardcoded here or in
the builder.

Risk: defined. Worst case per unit is ``wing_width_points − credit``, capped by
the ``max_loss_inr`` the ExitPlan declares (300 pts × 75 = ₹22,500 at the
default geometry, inside the ₹25,000 per-trade ceiling).
"""

from __future__ import annotations

from typing import Any

from backtest.strategy import regime_gate
from backtest.strategy.intent import Direction, MarketView
from backtest.strategy.short_strategy_base import ShortStrategyBase

#: Default geometry. The wings are what cap the loss, so the declared
#: ``max_loss_inr`` is the wing width × the largest lot the index carries here
#: (75). Raising ``wing_width_points`` past 300 without raising this number
#: (and the Layer-1 per-trade ceiling) would understate risk — the param's max
#: is pinned to keep the two in step.
DEFAULT_SHORT_OFFSET_POINTS = 100
DEFAULT_WING_POINTS = 300
MAX_WING_POINTS = 300
DECLARED_MAX_LOSS_INR = float(DEFAULT_WING_POINTS * 75)


class IronCondor(ShortStrategyBase):
    """Sell an OTM strangle, buy both wings — defined-risk range premium."""

    name = "iron_condor"
    version = "2.0"
    author = "quant-options-engineer"
    instrument_type = "options"
    eligible_instruments = ["NIFTY", "BANKNIFTY"]

    #: Declared VIX band: the Risk Board flags this strategy when a regime
    #: transition leaves the band. The pause itself arrives via on_alert.
    regime_vix_range = (15.0, 30.0)

    #: Entry-time level gate (see ``backtest.strategy.regime_gate``). The
    #: intelligence layer only pauses on a regime *change*; this holds the
    #: declared band at the moment of entry, which is when the risk is taken.
    regime_gate_mode = "enforce"
    block_trending_market = True
    iv_rv_min_edge = 0.0
    regime_require_data = False

    description = (
        "Iron condor: sells an out-of-the-money call and put and buys a wing "
        "beyond each, one expiry. Defined risk, capped at the wing width; "
        "earns theta in a range-bound market. Strikes are declared offsets "
        "from ATM, not a hardcoded ladder."
    )
    description_sections = {
        "overview": (
            "Four legs on one expiry: sold OTM call, sold OTM put, bought "
            "further-OTM call wing, bought further-OTM put wing. Net credit at "
            "entry; loss capped at the wing width by construction."
        ),
        "regime": (
            "Wants a range-bound, theta-paying session. A trend that walks "
            "through one sold strike loses on that side; the bought wing keeps "
            "the loss finite. Best when implied vol is rich to realised."
        ),
        "entry": (
            "NEUTRAL view — the structure is the signal, entered on the first "
            "bar after deploy. The portfolio intelligence layer can pause new "
            "entries on a VIX regime change, IV/RV dislocation, trend regime "
            "or session-phase alert."
        ),
        "construction": (
            "Four legs, one lot each: SELL (ATM + offset) CE, SELL (ATM − "
            "offset) PE, BUY (ATM + offset + wing) CE, BUY (ATM − offset − "
            "wing) PE. Offsets are parameters; the chain decides the actual "
            "strikes, snapped outward when a strike is missing so a wing is "
            "never tightened."
        ),
        "exits_risk": (
            "Hard stop is structural: structure_capped=true with a declared "
            "max_loss_inr of the wing width × lot size. Take profit at half "
            "the collected credit. DTE square-off two days before expiry; "
            "positional carry."
        ),
        "parameters": (
            "underlying=NIFTY; short_offset_points=100; wing_width_points=300; "
            "snap_policy='outer'; alert_response='pause'."
        ),
    }

    opening_structure = {
        "structure": "iron_condor",
        "strike_selection": "atm",
        "expiry_policy": "nearest",
    }

    execution = {
        "emits": [],
        "structures": {},
        "exit": {
            # The wings cap the loss, so the structure itself is the hard stop.
            "structure_capped": True,
            "max_loss_inr": DECLARED_MAX_LOSS_INR,
            "take_profit_pct": 0.5,
            "signal_flip": False,
            "min_days_to_expiry": 2,
        },
        "squareoff_minutes_before": 30,
        "quantity": 1,
        "min_quantity": 1,
        "max_quantity": 3,
        "carry_policy": "positional",
        "allowed_overrides": ["quantity", "exit"],
    }

    params = {
        "underlying": {
            "default": "NIFTY",
            "type": "str",
            "label": "Underlying",
            "tooltip": "Index to trade the iron condor on (NIFTY / BANKNIFTY).",
        },
        "short_offset_points": {
            "default": DEFAULT_SHORT_OFFSET_POINTS,
            "type": "int",
            "min": 0,
            "max": 200,
            "label": "Short Offset (points from ATM)",
            "tooltip": (
                "Distance from ATM for the sold call/put. 0 turns the condor "
                "into an ATM body (an iron fly)."
            ),
        },
        "wing_width_points": {
            "default": DEFAULT_WING_POINTS,
            "type": "int",
            "min": 50,
            "max": MAX_WING_POINTS,
            "label": "Wing Width (points)",
            "tooltip": (
                "Distance from the sold strike to the bought wing. This is the "
                "worst case per unit; raising it also raises max_loss_inr."
            ),
        },
        "snap_policy": {
            "default": "outer",
            "type": "str",
            "label": "Chain Gap Policy",
            "tooltip": (
                "'outer' keeps a wing at or beyond the declared width, 'inner' "
                "stays inside it, 'nearest' ignores direction."
            ),
        },
        "regime_gate_mode": {
            "default": "enforce",
            "type": "str",
            "label": "Regime Gate Mode",
            "tooltip": (
                "Entry-time level gate: 'enforce' blocks new entries when the "
                "regime level is outside this strategy's band, 'shadow' only "
                "records the refusal it would have made, 'off' disables it."
            ),
        },
        "block_trending_market": {
            "default": True,
            "type": "bool",
            "label": "Block Trending Entries",
            "tooltip": (
                "Refuse new entries while the trend factor says up/down — a "
                "trend walks through a sold strike. ADX is not available in "
                "the intelligence layer, so the trend factor is the axis."
            ),
        },
        "iv_rv_min_edge": {
            "default": 0.0,
            "type": "float",
            "min": -10.0,
            "max": 10.0,
            "label": "Min IV/RV Edge (vol pts)",
            "tooltip": (
                "Refuse new entries when implied vol is cheaper than realised "
                "vol by more than this. 0 refuses only a negative edge; set a "
                "wide negative value to switch the axis off."
            ),
        },
        "regime_require_data": {
            "default": False,
            "type": "bool",
            "label": "Require Regime Data",
            "tooltip": (
                "When on, a missing VIX / trend / IV-RV reading is itself a "
                "refusal. Off by default so a cold intelligence layer does "
                "not silently stop a strategy."
            ),
        },
        "alert_response": {
            "default": "pause",
            "type": "str",
            "label": "Alert Response",
            "tooltip": (
                "What a portfolio alert does: 'pause' stops new entries, "
                "'exit' also requests a close when this runner is a major "
                "contributor, 'ignore' takes no action."
            ),
        },
    }

    # --- geometry (parameterised, never hardcoded) -------------------------

    def leg_plan(self) -> list[dict[str, Any]]:
        """The four legs, built from this instance's parameters.

        Declared here rather than imported from the engine: plugins receive
        data from the engine (C2) and may not reach into ``backtest.options``.
        Offsets are signed points from ATM; the builder resolves them against
        the live chain and snaps outward when a strike is missing.
        """
        short = abs(
            int(
                getattr(self, "short_offset_points", DEFAULT_SHORT_OFFSET_POINTS)
                or 0
            )
        )
        wing = int(
            getattr(self, "wing_width_points", DEFAULT_WING_POINTS)
            or DEFAULT_WING_POINTS
        )
        if wing < 1:
            raise ValueError(f"wing_width_points must be >= 1, got {wing}")
        return [
            {"side": "SELL", "option_type": "CE", "offset_points": short},
            {"side": "SELL", "option_type": "PE", "offset_points": -short},
            {"side": "BUY", "option_type": "CE", "offset_points": short + wing},
            {"side": "BUY", "option_type": "PE", "offset_points": -(short + wing)},
        ]

    def build_opening_intent(self, view: MarketView | None) -> dict[str, Any] | None:
        """Attach the resolved leg plan to the opening intent.

        The bridge reads ``legs`` and ``snap_policy`` straight off this dict and
        hands them to the structure builder — one channel, no globals.
        """
        # Entry-time level gate: a band declared on the class is held
        # when the entry is actually taken, not only when it changes.
        if not regime_gate.entry_allowed(self):
            return None
        intent = super().build_opening_intent(view)
        if intent is None:
            return None
        intent["legs"] = self.leg_plan()
        intent["snap_policy"] = str(getattr(self, "snap_policy", "outer") or "outer")
        return intent

    # --- entry view: NEUTRAL, the structure is the signal ------------------

    def generate_market_view(self, candles) -> MarketView | None:
        if candles is None or candles.empty or "close" not in candles.columns:
            return None
        spot = float(candles["close"].iloc[-1])
        if spot <= 0:
            return None
        return MarketView(
            direction=Direction.NEUTRAL,
            confidence=1.0,
            underlying=str(getattr(self, "underlying", "NIFTY")).upper(),
            spot_price=spot,
            bar_timestamp=candles.index[-1],
        )
