"""Iron Condor (S5) — true 4-leg defined-risk options structure.

Sells an OTM strangle (short OTM call + short OTM put) and buys further OTM
wings (long OTM call + long OTM put) for defined risk. Range-bound, neutral
view; paper bucket only until risk-reviewed.

Spec:
- Signal: IV_7DTE > RV_20D + 3 vol pts AND ADX < 20 AND VIX 15-30.
- Structure: iron_condor (4 legs) — short OTM strangle + long OTM wings.
  Short legs at wing_distance_pct OTM each side; long wings at
  wing_distance_pct + wing_width_pct OTM each side.
- SL: premium moves adverse stop_loss_points; TP: take_profit_points of credit;
  time stop: min_days_to_expiry; EOD squareoff.
- Regime: only LOW_VOL_RANGE or NORMAL_RANGE (VIX 15-30).
- Kill: NIFTY moves > 300 pts; IV drops > 5 vol pts.
"""

from __future__ import annotations

from backtest.alerts.types import AlertType
from backtest.strategy.intent import Direction, MarketView
from backtest.strategy.templates import StructureStrategy


class IronCondor(StructureStrategy):
    """True 4-leg iron condor: sell OTM strangle, buy OTM wings."""

    name = "iron_condor"
    version = "2.0"
    author = "quant-options-engineer"
    template = "structure"
    instrument_type = "options"
    eligible_instruments = ["NIFTY", "BANKNIFTY"]

    description = (
        "Iron condor: sell OTM call + OTM put (same expiry), buy further OTM "
        "wings for defined risk. Neutral, range-bound structure. Paper bucket."
    )
    description_sections = {
        'overview': (
            'Iron condor: simultaneously sell an OTM call and an OTM put, and '
            'buy further OTM wings on both sides to cap risk. Defined-risk, '
            'neutral volatility-selling structure — profits from time decay and '
            'range-bound price action.'
        ),
        'regime': (
            'Works best in calm, range-bound markets (LOW_VOL_RANGE / '
            'NORMAL_RANGE, VIX 15-30). Struggles in trending or event-driven '
            'markets where price runs through a short leg.'
        ),
        'entry': (
            'Entry fires when IV is elevated vs realised (IV_7DTE > RV_20D + 3 '
            'vol pts), ADX < 20, and VIX in [15, 30]. Optional IV percentile '
            'filter can suppress entries in unfavourable regimes.'
        ),
        'construction': (
            'Four legs, same weekly expiry: SELL OTM call, SELL OTM put, BUY '
            'further OTM call wing, BUY further OTM put wing. Wing distance '
            'and width are configurable as % of spot.'
        ),
        'exits_risk': (
            'Fee-aware declared bracket: stop_loss_points / take_profit_points '
            'in premium points (or rupee via exit_unit). Trailing stop tightens '
            'as premium decays. EOD squareoff before close. Defined risk — max '
            'loss is bounded by wing width minus net credit.'
        ),
        'parameters': (
            "underlying=NIFTY; wing_distance_pct=1.0; wing_width_pct=2.0; "
            "exit_unit='points'; stop_loss_points=15; take_profit_points=8; "
            "trailing_stop_points=5; trailing_activation_points=3; "
            "squareoff_minutes_before_close=30; min_days_to_expiry=2; "
            "min_iv_percentile=0; max_iv_percentile=100; "
            "min_iv_spread_over_rv=3.0; vix_min=15.0; vix_max=30.0;"
            " adx_max=20.0; kill_nifty_move_pts=300; kill_iv_drop_vol_pts=5."
        ),
    }

    regime_vix_range = (15.0, 30.0)
    subscribed_alerts = (
        AlertType.PORTFOLIO_GAMMA_CRITICAL.value,
        AlertType.VIX_REGIME_CHANGE.value,
    )

    opening_structure = {
        "structure": "iron_condor",
        "strike_selection": "fixed_distance",
        "distance_pct": 1.0,
        "expiry_policy": "nearest",
    }

    execution = {
        "emits": [],
        "structures": {},
        "exit": {
            "stop_loss_points": 15.0,
            "take_profit_points": 8.0,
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
            "default": "NIFTY", "type": "str", "label": "Underlying",
            "tooltip": "Index (NIFTY / BANKNIFTY).",
        },
        "wing_distance_pct": {
            "default": 1.0, "type": "float", "min": 0.25, "max": 5.0,
            "label": "Short Wing Distance (%)",
            "tooltip": "OTM distance for the short call and short put, as % of spot.",
        },
        "wing_width_pct": {
            "default": 1.0, "type": "float", "min": 0.25, "max": 5.0,
            "label": "Long Wing Width (%)",
            "tooltip": "Additional OTM distance for the long call and long put "
            "wings, as % of spot.",
        },
        "exit_unit": {
            "default": "points", "type": "str", "label": "Exit Unit",
            "tooltip": "'points' = points of premium; 'rupee' = absolute ₹ per structure.",
        },
        "stop_loss_points": {
            "default": 15.0, "type": "float", "min": 1.0, "max": 500.0,
            "label": "Stop Loss (pts)",
            "tooltip": "Adverse move in pts of premium that closes the structure.",
        },
        "take_profit_points": {
            "default": 8.0, "type": "float", "min": 1.0, "max": 500.0,
            "label": "Take Profit (pts)",
            "tooltip": "Favourable move in pts of premium that closes the structure.",
        },
        "stop_loss_rupee": {
            "default": 0.0, "type": "float", "min": 0.0, "max": 100000.0,
            "label": "Stop Loss (rupees)",
            "tooltip": "Absolute ₹ stop per structure (exit_unit='rupee'). 0 = disabled.",
        },
        "take_profit_rupee": {
            "default": 0.0, "type": "float", "min": 0.0, "max": 100000.0,
            "label": "Take Profit (rupees)",
            "tooltip": "Absolute ₹ target per structure (exit_unit='rupee'). 0 = disabled.",
        },
        "trailing_stop_points": {
            "default": 5.0, "type": "float", "min": 0.0, "max": 200.0,
            "label": "Trailing Stop (pts)", "tooltip": "0 disables.",
        },
        "trailing_activation_points": {
            "default": 3.0, "type": "float", "min": 0.0, "max": 200.0,
            "label": "Trailing Activation (pts)", "tooltip": "Start trailing after this profit.",
        },
        "squareoff_minutes_before_close": {
            "default": 30, "type": "int", "min": 0, "max": 240,
            "label": "EOD Squareoff (min)", "tooltip": "Square off before close.",
        },
        "min_days_to_expiry": {
            "default": 2, "type": "int", "min": 0, "max": 30,
            "label": "Min DTE", "tooltip": "Minimum days to expiry to enter.",
        },
        "min_iv_percentile": {
            "default": 0.0, "type": "float", "min": 0.0, "max": 100.0,
            "label": "Min IV Percentile", "tooltip": "0 disables.",
        },
        "max_iv_percentile": {
            "default": 100.0, "type": "float", "min": 0.0, "max": 100.0,
            "label": "Max IV Percentile", "tooltip": "100 disables.",
        },
        "min_iv_spread_over_rv": {
            "default": 3.0, "type": "float", "min": 0.0, "max": 20.0,
            "label": "Min IV Spread over RV (vol pts)",
            "tooltip": "Required IV_7DTE - RV_20D spread to enter.",
        },
        "vix_min": {
            "default": 15.0, "type": "float", "min": 5.0, "max": 50.0,
            "label": "Min VIX", "tooltip": "Below this, IV too cheap to sell.",
        },
        "vix_max": {
            "default": 30.0, "type": "float", "min": 5.0, "max": 100.0,
            "label": "Max VIX", "tooltip": "Above this, IV too expensive / risky.",
        },
        "adx_max": {
            "default": 20.0, "type": "float", "min": 5.0, "max": 100.0,
            "label": "Max ADX", "tooltip": "Above this, market is trending.",
        },
        "kill_nifty_move_pts": {
            "default": 300.0, "type": "float", "min": 50.0, "max": 2000.0,
            "label": "Kill: NIFTY Move (pts)",
            "tooltip": "Intraday move beyond this triggers kill.",
        },
        "kill_iv_drop_vol_pts": {
            "default": 5.0, "type": "float", "min": 0.0, "max": 50.0,
            "label": "Kill: IV Drop (vol pts)",
            "tooltip": "IV drop beyond this triggers kill.",
        },
    }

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
