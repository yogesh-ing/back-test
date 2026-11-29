"""BrokenWingButterfly — 3-leg, defined-risk, single-expiry premium sale.

The third structure in the multi-leg family, and the first with **three** legs:
the builder has always supported 2–4, this is the plugin that proves it end to
end. Geometry is the classic 1-2-1 ratio, declared as offsets from ATM and
resolved against the live chain — nothing is hardcoded here or in the builder.

Call side (default, ``skew_side='call'``), ATM 25000, body 100, wing 300::

    BUY  1 CE 24900     (inner wing, ATM − inner_offset_points)
    SELL 2 CE 25100     (body,   ATM + body_offset_points)
    BUY  1 CE 25400     (far wing, body + wing_width_points)

The two sold calls are financed by the inner bought call, so the structure is
entered for a **net credit** — but the far wing is *closer* than the inner one
by design (the "break"). That asymmetry is what makes it cheap and what makes
its risk one-sided:

* below the inner wing everything expires worthless → keep the credit;
* above the far wing the payoff is flat, capped at ``wing − (inner + body)``
  points per unit. At the defaults that is 200 points × 75 = **₹15,000**,
  inside the ₹25,000 per-trade ceiling.

Risk is defined on both sides by construction (only calls, one expiry), so the
structure *is* the hard stop — the same contract ``iron_condor`` makes. The
declared ``max_loss_inr`` is the worst case the parameter bounds can produce
(300 points × 75 = ₹22,500); :meth:`leg_plan` refuses a geometry that would
exceed it, so the number declared is never an understatement.
"""

from __future__ import annotations

from typing import Any

from backtest.strategy import regime_gate
from backtest.strategy.intent import Direction, MarketView
from backtest.strategy.short_strategy_base import ShortStrategyBase

#: Default geometry. The body is 100 points out, the far wing 300 points from
#: the body, the inner wing at ATM.
DEFAULT_BODY_OFFSET_POINTS = 100
DEFAULT_WING_POINTS = 300
DEFAULT_INNER_OFFSET_POINTS = 0
MAX_WING_POINTS = 350
MAX_BODY_OFFSET_POINTS = 200
MAX_INNER_OFFSET_POINTS = 100

#: Worst case the parameter bounds allow: 350 − (0 + 50) = 300 points.
MAX_RISK_POINTS = 300
DECLARED_MAX_LOSS_INR = float(MAX_RISK_POINTS * 75)

#: Supported skews. ``call`` sells above the market, ``put`` below; the
#: geometry is mirrored, never redefined.
SKEW_SIDES = ("call", "put")


class BrokenWingButterfly(ShortStrategyBase):
    """1-2-1 butterfly with the far wing closer than the inner wing."""

    name = "broken_wing_butterfly"
    version = "1.0"
    author = "quant-options-engineer"
    instrument_type = "options"
    eligible_instruments = ["NIFTY", "BANKNIFTY"]

    #: Declared VIX band, held at entry by the level gate below.
    regime_vix_range = (15.0, 30.0)

    #: Entry-time level gate (see ``backtest.strategy.regime_gate``). The
    #: intelligence layer only pauses on a regime *change*; this holds the
    #: declared band at the moment of entry, which is when the risk is taken.
    regime_gate_mode = "enforce"
    block_trending_market = True
    iv_rv_min_edge = 0.0
    regime_require_data = False

    description = (
        "Broken-wing butterfly: three legs, one expiry, entered for a net "
        "credit. Sells two calls (or puts) at the same strike and caps the "
        "risk with a far wing that sits closer than the inner one. Defined "
        "risk, capped at the wing gap; strikes are declared offsets from ATM, "
        "not a hardcoded ladder."
    )
    description_sections = {
        "overview": (
            "Three legs on one expiry: one bought inner wing, two sold at the "
            "body, one bought far wing. The broken (asymmetric) wing makes the "
            "structure a credit; because every leg is the same option type, "
            "the payoff is capped on both sides by construction."
        ),
        "regime": (
            "Wants a market that stalls above (call skew) or below (put skew) "
            "the body and vol that is not cheap to realised. The entry-time "
            "level gate refuses the open when VIX is outside the declared "
            "band, when the trend factor is trending, or when the IV/RV edge "
            "is below the declared minimum."
        ),
        "entry": (
            "NEUTRAL view — the structure is the signal, entered on the first "
            "bar after deploy provided the regime level gate allows it. A "
            "shadow-mode gate records the refusals it would have made without "
            "blocking, so the thresholds can be calibrated on live data."
        ),
        "construction": (
            "Three legs, 1-2-1 lots: BUY inner wing at ATM − inner_offset, "
            "SELL two at ATM + body_offset, BUY far wing at body + wing. The "
            "put skew mirrors every offset. Offsets are parameters; the chain "
            "decides the actual strikes, snapped outward so a wing is never "
            "tightened toward the body."
        ),
        "exits_risk": (
            "Hard stop is structural: structure_capped=true with a declared "
            "max_loss_inr of the worst wing gap the bounds allow. Take profit "
            "at half the collected credit. DTE square-off two days before "
            "expiry; positional carry."
        ),
        "parameters": (
            "underlying=NIFTY; skew_side=call; body_offset_points=100; "
            "wing_width_points=300; inner_wing_offset_points=0; "
            "regime_gate_mode=enforce; snap_policy='outer'; "
            "alert_response='pause'."
        ),
    }

    opening_structure = {
        "structure": "broken_wing_butterfly",
        "strike_selection": "atm",
        "expiry_policy": "nearest",
    }

    execution = {
        "emits": [],
        "structures": {},
        "exit": {
            # Defined risk by construction; the declared ceiling is the worst
            # case the parameter bounds allow.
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
            "tooltip": "Index to trade the broken-wing butterfly on.",
        },
        "skew_side": {
            "default": "call",
            "type": "str",
            "label": "Skew Side (call / put)",
            "tooltip": (
                "'call' sells above the market (risk on a rally), 'put' "
                "sells below it (risk on a sell-off). Every offset mirrors."
            ),
        },
        "body_offset_points": {
            "default": DEFAULT_BODY_OFFSET_POINTS,
            "type": "int",
            "min": 50,
            "max": MAX_BODY_OFFSET_POINTS,
            "label": "Body Offset (points from ATM)",
            "tooltip": (
                "Where the two sold legs sit. Raising it widens the flat "
                "profit zone and moves the risk further away."
            ),
        },
        "wing_width_points": {
            "default": DEFAULT_WING_POINTS,
            "type": "int",
            "min": 50,
            "max": MAX_WING_POINTS,
            "label": "Far Wing (points from body)",
            "tooltip": (
                "Distance from the body to the bought far wing. Must exceed "
                "body + inner offset, otherwise there is no break and no "
                "credit. The gap is the worst case per unit."
            ),
        },
        "inner_wing_offset_points": {
            "default": DEFAULT_INNER_OFFSET_POINTS,
            "type": "int",
            "min": 0,
            "max": MAX_INNER_OFFSET_POINTS,
            "label": "Inner Wing Offset (points toward ATM)",
            "tooltip": (
                "How far the bought inner wing sits from ATM. 0 puts it at "
                "ATM; raising it reduces the credit and the risk."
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
                "trend walks through the body. ADX is not available in the "
                "intelligence layer, so the trend factor is the axis."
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

    def _geometry(self) -> tuple[str, str, int, int, int]:
        """Resolve ``(skew, option_type, body, wing, inner)`` from params."""
        skew = str(getattr(self, "skew_side", "call") or "call").strip().lower()
        if skew not in SKEW_SIDES:
            raise ValueError(f"skew_side must be one of {SKEW_SIDES}, got {skew!r}")
        body = int(
            getattr(self, "body_offset_points", DEFAULT_BODY_OFFSET_POINTS)
            or DEFAULT_BODY_OFFSET_POINTS
        )
        wing = int(
            getattr(self, "wing_width_points", DEFAULT_WING_POINTS)
            or DEFAULT_WING_POINTS
        )
        inner = int(getattr(self, "inner_wing_offset_points", 0) or 0)
        if body < 1:
            raise ValueError(f"body_offset_points must be >= 1, got {body}")
        if wing < 1:
            raise ValueError(f"wing_width_points must be >= 1, got {wing}")
        if inner < 0:
            raise ValueError(f"inner_wing_offset_points must be >= 0, got {inner}")
        risk_points = self._risk_points(wing, inner, body)
        if risk_points <= 0:
            # Signed, never absolute: a far wing *inside* the body is a debit
            # fly, not a shallow break, and must not borrow the same number.
            raise ValueError(
                "broken_wing_butterfly needs wing_width_points > "
                f"body_offset_points + inner_wing_offset_points "
                f"(got wing={wing}, body={body}, inner={inner}) — otherwise "
                "there is no break, no credit, and nothing to call a wing"
            )
        if risk_points > MAX_RISK_POINTS:
            raise ValueError(
                f"worst case {risk_points} points exceeds the declared "
                f"max_loss_inr ceiling ({MAX_RISK_POINTS} points × 75 = "
                f"₹{DECLARED_MAX_LOSS_INR:,.0f}); narrow the wing"
            )
        return skew, ("CE" if skew == "call" else "PE"), body, wing, inner

    @staticmethod
    def _risk_points(wing: int, inner: int, body: int) -> int:
        """Worst case per unit: the far wing sits ``wing`` from the body, the
        inner wing ``inner + body`` — the gap between them is the loss.

        Signed on purpose: a non-positive result means the far wing is at or
        inside the inner one, which is not a broken wing at all and must be
        refused rather than measured.
        """
        return int(wing) - (int(inner) + int(body))

    def leg_plan(self) -> list[dict[str, Any]]:
        """The three legs, built from this instance's parameters.

        Declared here rather than imported from the engine: plugins receive
        data from the engine (C2) and may not reach into ``backtest.options``.
        Offsets are signed points from ATM; the body carries two lots (the
        1-2-1 ratio) via ``quantity`` — never a duplicated leg.
        """
        skew, option_type, body, wing, inner = self._geometry()
        sign = 1 if skew == "call" else -1
        far = body + wing
        return [
            # Inner wing: bought, nearest the money — pays for the body.
            {"side": "BUY", "option_type": option_type, "offset_points": sign * -inner},
            # Body: the two sold lots.
            {
                "side": "SELL",
                "option_type": option_type,
                "offset_points": sign * body,
                "quantity": 2,
            },
            # Far wing: bought, the "break" — closer than the inner one.
            {"side": "BUY", "option_type": option_type, "offset_points": sign * far},
        ]

    def build_opening_intent(self, view: MarketView | None) -> dict[str, Any] | None:
        """Attach the resolved leg plan to the opening intent.

        The bridge reads ``legs`` and ``snap_policy`` straight off this dict and
        hands them to the structure builder — one channel, no globals.
        """
        # Entry-time level gate: a band declared on the class is held when the
        # entry is actually taken, not only when it changes.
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
