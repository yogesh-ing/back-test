"""Option structure builders — convert a view + strike into executable legs.

Each structure class takes a :class:`MarketView`, selected strikes, and an
option chain, and produces a :class:`TradeIntent` with the specific legs.

Usage::

    from backtest.options.structures import BullCallSpread

    structure = BullCallSpread()
    intent = structure.build(
        view=bullish_view,
        long_strike=Decimal("24800"),
        short_strike=Decimal("25000"),
        chain_data={...},
        expiry=date(2026, 9, 24),
    )

V1 scope: ``LongCall``, ``LongPut``, ``BullCallSpread``, ``BearPutSpread``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from backtest.instruments.option import OptionContract
from backtest.options.quote_providers import bs_price
from backtest.strategy.intent import (
    MarketView,
    OptionLeg,
    TradeIntent,
)

from typing import Any


# ---------------------------------------------------------------------------
# Base class
# ---------------------------------------------------------------------------

class OptionStructure(ABC):
    """Base class for option structure builders.

    Subclasses implement :meth:`build` to produce a :class:`TradeIntent`
    from a view and selected strikes.
    """

    name: str = ""
    description: str = ""
    min_legs: int = 1
    max_legs: int = 1
    #: Whether the loss is capped **by construction** (bought wings, long
    #: premium) rather than by a stop in the ExitPlan. It travels on the intent
    #: and is charged to its own risk pool (ADR-01), so every builder must
    #: declare it — default ``True`` for single-leg/long-premium structures,
    #: overridden by the naked short-premium builders.
    is_defined_risk: bool = True

    @abstractmethod
    def build(
        self,
        view: MarketView,
        strikes: list[Decimal],
        chain: dict[Decimal, OptionContract],
        expiry: date,
        strategy_name: str = "",
        distance_pct: float | None = None,
    ) -> TradeIntent:
        """Build a TradeIntent from the given parameters.

        Parameters
        ----------
        view:
            The directional view from the strategy.
        strikes:
            Selected strike(s) from the selector layer.
        chain:
            Available contracts keyed by strike (one expiry only).
        expiry:
            The expiry date for all legs.
        strategy_name:
            Name of the originating strategy (for audit).
        """
        ...

    def _get_contract(
        self,
        strike: Decimal,
        option_type: str,
        chain: dict[Decimal, OptionContract],
    ) -> OptionContract:
        """Look up a contract from the chain by strike and type.

        Raises ``ValueError`` if not found.
        """
        # Chain is keyed by strike; look for the matching option_type
        # In V1, chain is flat: {strike: contract}
        # For multi-type chains, we may need to extend this.
        contract = chain.get(strike)
        if contract is None:
            raise ValueError(
                f"No contract found for strike {strike} (option_type={option_type})"
            )
        return contract

    def _build_leg(
        self,
        contract: OptionContract,
        side: str,
        quantity: int = 1,
    ) -> OptionLeg:
        """Build an OptionLeg from a contract."""
        return OptionLeg(
            instrument_token=contract.instrument_token,
            trading_symbol=contract.trading_symbol,
            side=side,
            quantity=quantity,
            lot_size=contract.lot_size,
        )

    def _contract_at(
        self,
        chain: Any,
        strike: Decimal,
        option_type: str,
    ) -> OptionContract:
        """Fetch the contract at ``strike`` from either chain shape.

        Flat ``{strike: contract}`` → contract as-is. Nested
        ``{strike: {"CE": c, "PE": c}}`` → pick the requested side.
        """
        entry = chain.get(strike)
        if entry is None:
            raise ValueError(f"No contract found for strike {strike}")
        if isinstance(entry, dict):
            contract = entry.get(option_type)
            if contract is None:
                raise ValueError(
                    f"No {option_type} contract at strike {strike}"
                )
            return contract
        return entry

    def _estimate_net_premium(
        self,
        priced_legs: list[tuple[OptionContract, OptionLeg]],
        view: MarketView,
        expiry: date,
    ) -> Decimal:
        """Model-estimate the structure's net premium (T0.1).

        Prices each leg with the same Black-Scholes kernel the synthetic
        quote provider uses, so :attr:`TradeIntent.estimated_premium` is a
        sensible pre-trade number instead of a hard ``0``.

        Positive = net debit (you pay), negative = net credit.

        Returns ``Decimal("0")`` — "not estimated" — when the estimate is
        impossible, rather than guessing: no spot on the view, no bar
        timestamp (dates stay deterministic — this never falls back to
        ``date.today()``), a non-positive time to expiry, or a contract
        carrying no modelled vol (e.g. a real vendor chain).
        """
        spot = float(view.spot_price or 0)
        if spot <= 0 or view.bar_timestamp is None:
            return Decimal("0")

        as_of_date = getattr(view.bar_timestamp, "date", lambda: view.bar_timestamp)()
        try:
            dte = (expiry - as_of_date).days
        except TypeError:
            return Decimal("0")
        if dte <= 0:
            return Decimal("0")
        years = dte / 365.0

        net = Decimal("0")
        for contract, leg in priced_legs:
            contract = getattr(contract, "contract", contract)
            vol = contract.metadata.get("vol")
            if not vol:
                continue
            option_type = (
                contract.option_type.value
                if hasattr(contract.option_type, "value")
                else str(contract.option_type)
            )
            premium = bs_price(
                spot, float(contract.strike), years, float(vol), option_type
            )
            value = Decimal(str(premium)) * Decimal(str(leg.total_quantity))
            net += value if leg.side == "BUY" else -value

        return net.quantize(Decimal("0.01"))


# ---------------------------------------------------------------------------
# Long Call
# ---------------------------------------------------------------------------

class LongCall(OptionStructure):
    """Buy a call option — bullish directional trade.

    Maximum loss: premium paid.
    Maximum gain: unlimited (theoretically).
    Breakeven: strike + premium.
    """

    name = "long_call"
    description = "Long call — buy a call option for unlimited upside."
    min_legs = 1
    max_legs = 1

    def build(
        self,
        view: MarketView,
        strikes: list[Decimal],
        chain: dict[Decimal, OptionContract],
        expiry: date,
        strategy_name: str = "",
        distance_pct: float | None = None,
    ) -> TradeIntent:
        if not strikes:
            raise ValueError("LongCall requires at least one strike")

        strike = strikes[0]
        contract = self._get_contract(strike, "CE", chain)
        leg = self._build_leg(contract, "BUY")

        return TradeIntent(
            view=view,
            structure_type="long_call",
            estimated_premium=self._estimate_net_premium(
                [(contract, leg)], view, expiry
            ),
            legs=(leg,),
            expiry=expiry,
            strategy_name=strategy_name,
            is_defined_risk=self.is_defined_risk,
            metadata={
                "strike": str(strike),
                "option_type": "CE",
                # Per-leg strike map keyed by trading symbol — the paper
                # broker reads this to stamp strikes on each position.
                "strikes": {leg.trading_symbol: str(strike)},
            },
        )


# ---------------------------------------------------------------------------
# Long Put
# ---------------------------------------------------------------------------


class LongPut(OptionStructure):
    """Buy a put option — bearish directional trade.

    Maximum loss: premium paid.
    Maximum gain: strike - premium (stock goes to zero).
    Breakeven: strike - premium.
    """

    name = "long_put"
    description = "Long put — buy a put option for bearish exposure."
    min_legs = 1
    max_legs = 1

    def build(
        self,
        view: MarketView,
        strikes: list[Decimal],
        chain: dict[Decimal, OptionContract],
        expiry: date,
        strategy_name: str = "",
        distance_pct: float | None = None,
    ) -> TradeIntent:
        if not strikes:
            raise ValueError("LongPut requires at least one strike")

        strike = strikes[0]
        contract = self._get_contract(strike, "PE", chain)
        leg = self._build_leg(contract, "BUY")

        return TradeIntent(
            view=view,
            structure_type="long_put",
            estimated_premium=self._estimate_net_premium(
                [(contract, leg)], view, expiry
            ),
            legs=(leg,),
            expiry=expiry,
            strategy_name=strategy_name,
            is_defined_risk=self.is_defined_risk,
            metadata={
                "strike": str(strike),
                "option_type": "PE",
                "strikes": {leg.trading_symbol: str(strike)},
            },
        )


# ---------------------------------------------------------------------------
# Bull Call Spread
# ---------------------------------------------------------------------------

class BullCallSpread(OptionStructure):
    """Buy lower-strike call + sell higher-strike call — limited bullish trade.

    Maximum loss: net premium paid (debit).
    Maximum gain: difference between strikes - net premium.
    Breakeven: long strike + net premium.
    """

    name = "bull_call_spread"
    description = (
        "Bull call spread — buy ITM call, sell OTM call for capped upside."
    )
    min_legs = 2
    max_legs = 2

    def build(
        self,
        view: MarketView,
        strikes: list[Decimal],
        chain: dict[Decimal, OptionContract],
        expiry: date,
        strategy_name: str = "",
        distance_pct: float | None = None,
    ) -> TradeIntent:
        if len(strikes) < 2:
            raise ValueError("BullCallSpread requires exactly 2 strikes")

        long_strike, short_strike = sorted(strikes)[:2]

        long_contract = self._get_contract(long_strike, "CE", chain)
        short_contract = self._get_contract(short_strike, "CE", chain)

        long_leg = self._build_leg(long_contract, "BUY")
        short_leg = self._build_leg(short_contract, "SELL")

        return TradeIntent(
            view=view,
            structure_type="bull_call_spread",
            estimated_premium=self._estimate_net_premium(
                [(long_contract, long_leg), (short_contract, short_leg)],
                view,
                expiry,
            ),
            legs=(long_leg, short_leg),
            expiry=expiry,
            strategy_name=strategy_name,
            is_defined_risk=self.is_defined_risk,
            metadata={
                "long_strike": str(long_strike),
                "short_strike": str(short_strike),
                "spread_width": str(short_strike - long_strike),
                "option_type": "CE",
                "strikes": {
                    long_leg.trading_symbol: str(long_strike),
                    short_leg.trading_symbol: str(short_strike),
                },
            },
        )


# ---------------------------------------------------------------------------
# Bear Put Spread
# ---------------------------------------------------------------------------

class BearPutSpread(OptionStructure):
    """Buy higher-strike put + sell lower-strike put — limited bearish trade.

    Maximum loss: net premium paid (debit).
    Maximum gain: difference between strikes - net premium.
    Breakeven: long strike - net premium.
    """

    name = "bear_put_spread"
    description = (
        "Bear put spread — buy OTM put, sell ITM put for capped downside."
    )
    min_legs = 2
    max_legs = 2

    def build(
        self,
        view: MarketView,
        strikes: list[Decimal],
        chain: dict[Decimal, OptionContract],
        expiry: date,
        strategy_name: str = "",
        distance_pct: float | None = None,
    ) -> TradeIntent:
        if len(strikes) < 2:
            raise ValueError("BearPutSpread requires exactly 2 strikes")

        long_strike, short_strike = sorted(strikes, reverse=True)[:2]
        # long_strike > short_strike for puts

        long_contract = self._get_contract(long_strike, "PE", chain)
        short_contract = self._get_contract(short_strike, "PE", chain)

        long_leg = self._build_leg(long_contract, "BUY")
        short_leg = self._build_leg(short_contract, "SELL")

        return TradeIntent(
            view=view,
            structure_type="bear_put_spread",
            estimated_premium=self._estimate_net_premium(
                [(long_contract, long_leg), (short_contract, short_leg)],
                view,
                expiry,
            ),
            legs=(long_leg, short_leg),
            expiry=expiry,
            strategy_name=strategy_name,
            is_defined_risk=self.is_defined_risk,
            metadata={
                "long_strike": str(long_strike),
                "short_strike": str(short_strike),
                "spread_width": str(long_strike - short_strike),
                "option_type": "PE",
                "strikes": {
                    long_leg.trading_symbol: str(long_strike),
                    short_leg.trading_symbol: str(short_strike),
                },
            },
        )


# ---------------------------------------------------------------------------
# Short Strangle
# ---------------------------------------------------------------------------

class ShortStrangle(OptionStructure):
    """Sell an OTM call + OTM put — neutral premium-selling trade.

    Strike selection (spec 2026-09-18 "Time-Based Auto Trade" family):
    call = first chain strike strictly above spot × (1 + otm_pct),
    put = first chain strike strictly below spot × (1 − otm_pct).
    Default 2% OTM (the spec's "OR +2% to +3% OTM" arm; delta-based
    selection needs per-strike Greeks the V1 chain doesn't carry).
    Selected from the merged CE+PE chain keys, ignoring the generic
    selector's strikes (ATM-plus-neighbour is wrong for a strangle).

    Maximum gain: net premium received. Maximum loss: unlimited.
    """

    is_defined_risk = False

    name = "strangle"
    description = (
        "Short strangle — sell OTM call above spot and OTM put below "
        "spot (~2% each) for net credit."
    )
    min_legs = 2
    max_legs = 2

    OTM_PCT = 2.0

    def build(
        self,
        view: MarketView,
        strikes: list[Decimal],
        chain: Any,
        expiry: date,
        strategy_name: str = "",
        distance_pct: float | None = None,
    ) -> TradeIntent:
        """Build the 2-leg credit strangle.

        ``chain`` accepts both shapes: the flat {strike: contract}
        (single-side chains - contract used as-is) and the two-sided nested
        {strike: {"CE": c, "PE": c}} (the bridge's BOTH path). Selects
        its own strikes from the chain keys + spot, ignoring the generic
        selector's output (ATM-plus-neighbour is wrong for a strangle).
        """
        spot = float(view.spot_price or 0)
        if spot <= 0:
            raise ValueError("ShortStrangle requires a positive spot in the view")
        if not chain:
            raise ValueError("ShortStrangle requires a non-empty chain")

        # The strategy's declared distance wins; OTM_PCT is the default
        # for legacy callers that declare none. (Before the Phase 2 wiring
        # fix the declaration never reached this builder at all — legs
        # were right only because the two values happened to coincide.)
        otm_pct = float(distance_pct) if distance_pct is not None else self.OTM_PCT
        band = otm_pct / 100.0
        call_target = Decimal(str(spot * (1.0 + band)))
        put_target = Decimal(str(spot * (1.0 - band)))
        all_strikes = sorted(
            s for s, c in chain.items() if c
        )

        call_strike = next((s for s in all_strikes if s > call_target), None)
        put_strike = next((s for s in reversed(all_strikes) if s < put_target), None)
        if call_strike is None or put_strike is None:
            raise ValueError(
                f"ShortStrangle: no strikes beyond ±{otm_pct}% band "
                f"(spot={spot}, call_target={call_target}, put_target={put_target})"
            )

        call_contract = self._contract_at(chain, call_strike, "CE")
        put_contract = self._contract_at(chain, put_strike, "PE")
        call_leg = self._build_leg(call_contract, "SELL")
        put_leg = self._build_leg(put_contract, "SELL")

        return TradeIntent(
            view=view,
            structure_type="strangle",
            estimated_premium=self._estimate_net_premium(
                [(call_contract, call_leg), (put_contract, put_leg)],
                view,
                expiry,
            ),
            legs=(call_leg, put_leg),
            expiry=expiry,
            strategy_name=strategy_name,
            is_defined_risk=self.is_defined_risk,
            metadata={
                "call_strike": str(call_strike),
                "put_strike": str(put_strike),
                "option_type": "BOTH",
                "strikes": {
                    call_leg.trading_symbol: str(call_strike),
                    put_leg.trading_symbol: str(put_strike),
                },
            },
        )


# ---------------------------------------------------------------------------
# Straddles (Long Debit & Short Credit — Phase 4 / OPT-4)
# ---------------------------------------------------------------------------

class _StraddleBase(OptionStructure):
    """Shared ATM strike + two-sided CE/PE resolution for straddles."""

    min_legs = 2
    max_legs = 2
    leg_side: str = "BUY"

    def _resolve_atm_strike(
        self,
        view: MarketView,
        strikes: list[Decimal],
        chain: Any,
    ) -> Decimal:
        if not chain:
            raise ValueError(f"{type(self).__name__} requires a non-empty chain")
        if strikes:
            return Decimal(str(strikes[0]))
        spot = float(view.spot_price or 0)
        if spot <= 0:
            raise ValueError(
                f"{type(self).__name__} requires either selected strikes or a positive spot"
            )
        spot_dec = Decimal(str(spot))
        candidates = sorted(s for s, c in chain.items() if c)
        if not candidates:
            raise ValueError(f"{type(self).__name__} found no strikes in chain")
        return min(candidates, key=lambda s: abs(Decimal(str(s)) - spot_dec))

    def _require_both_sides(
        self,
        chain: Any,
        strike: Decimal,
    ) -> tuple[OptionContract, OptionContract]:
        entry = chain.get(strike)
        if entry is None:
            raise ValueError(f"No contract found for strike {strike}")
        if not isinstance(entry, dict):
            raise ValueError(
                f"{type(self).__name__} requires a two-sided chain "
                f"{{strike: {{'CE': c, 'PE': c}}}} at strike {strike}"
            )
        call_contract = entry.get("CE")
        put_contract = entry.get("PE")
        if call_contract is None or put_contract is None:
            missing = "CE" if call_contract is None else "PE"
            raise ValueError(f"No {missing} contract at strike {strike}")
        return call_contract, put_contract

    def build(
        self,
        view: MarketView,
        strikes: list[Decimal],
        chain: Any,
        expiry: date,
        strategy_name: str = "",
        distance_pct: float | None = None,
    ) -> TradeIntent:
        atm_strike = self._resolve_atm_strike(view, strikes, chain)
        call_contract, put_contract = self._require_both_sides(chain, atm_strike)
        call_leg = self._build_leg(call_contract, self.leg_side)
        put_leg = self._build_leg(put_contract, self.leg_side)

        return TradeIntent(
            view=view,
            structure_type=self.name,
            estimated_premium=self._estimate_net_premium(
                [(call_contract, call_leg), (put_contract, put_leg)],
                view,
                expiry,
            ),
            legs=(call_leg, put_leg),
            expiry=expiry,
            strategy_name=strategy_name,
            is_defined_risk=self.is_defined_risk,
            metadata={
                "strike": str(atm_strike),
                "call_strike": str(atm_strike),
                "put_strike": str(atm_strike),
                "option_type": "BOTH",
                "strikes": {
                    call_leg.trading_symbol: str(atm_strike),
                    put_leg.trading_symbol: str(atm_strike),
                },
            },
        )


class LongStraddle(_StraddleBase):
    """Buy ATM call + ATM put at the same strike — defined-risk volatility debit.

    Maximum loss: total net debit paid (``structure_capped=True`` valid).
    Maximum gain: unlimited on upside, strike − premium on downside.
    """

    name = "long_straddle"
    description = (
        "Long straddle — buy ATM call and ATM put at the same strike "
        "for net debit (capped loss)."
    )
    leg_side = "BUY"
    is_defined_risk = True

    def max_loss_description(self) -> str:
        return "net_debit"


class ShortStraddle(_StraddleBase):
    """Sell ATM call + ATM put at the same strike — neutral premium-selling trade.

    Maximum gain: net premium received. Maximum loss: unlimited (requires an
    explicit hard stop in ``ExitPlan``; ``structure_capped=True`` alone is refused).
    """

    name = "short_straddle"
    description = (
        "Short straddle — sell ATM call and ATM put at the same strike "
        "for net credit (undefined risk; hard stop mandatory)."
    )
    leg_side = "SELL"
    is_defined_risk = False

    def max_loss_description(self) -> str:
        return "unlimited"


# ---------------------------------------------------------------------------
# Parameterised multi-leg structures (single expiry, 2-4 legs)
# ---------------------------------------------------------------------------

#: How a leg honours a gap in the chain when its target strike is absent.
#: ``outer`` (default) never tightens a wing; ``inner`` never widens one;
#: ``nearest`` ignores direction. Unknown values are refused, never guessed.
_SNAP_POLICIES = ("outer", "inner", "nearest")

#: Single-expiry multi-leg names served by :class:`MultiLegStructure`. The
#: name selects the audit label and risk entitlement; the geometry still comes
#: from the strategy's declared ``legs``.
_MULTI_LEG_STRUCTURES = frozenset(
    {"iron_fly", "iron_condor", "broken_wing_butterfly", "multi_leg"}
)


def _to_decimal(value: Any, field: str) -> Decimal:
    """Coerce a plan number to ``Decimal``, refusing anything non-numeric."""
    try:
        return value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"LegPlan: {field} must be a number, got {value!r}") from exc


@dataclass(frozen=True)
class LegPlan:
    """One leg of a multi-leg structure, stated as an offset from ATM.

    Nothing about the structure is hardcoded: the strategy declares
    ``legs=[...]`` in its ``opening_structure`` and the builder resolves each
    offset against the live chain. Offsets are **signed** — positive is above
    ATM, negative below — and exactly one of :attr:`offset_points` /
    :attr:`offset_pct` carries the distance.

    Examples (NIFTY ATM 25000)::

        LegPlan("SELL", "CE", offset_points=0)       # 25000 CE
        LegPlan("SELL", "PE", offset_points=0)       # 25000 PE
        LegPlan("BUY",  "CE", offset_points=300)     # 25300 CE
        LegPlan("BUY",  "PE", offset_points=-300)    # 24700 PE

    Parameters
    ----------
    side:
        ``"BUY"`` or ``"SELL"``.
    option_type:
        ``"CE"`` or ``"PE"``.
    offset_points:
        Distance from ATM in points (may be negative).
    offset_pct:
        Distance from ATM as a percent of spot (e.g. ``1.2`` → ATM × 1.012).
    snap:
        Per-leg override of the chain-gap policy (``outer``/``inner``/
        ``nearest``). ``None`` uses the builder's ``snap_policy``.
    quantity:
        Lots for this leg. Two legs at the same strike and side are refused —
        use ``quantity`` for size, not a duplicate leg.
    """

    side: str
    option_type: str
    offset_points: Decimal | None = None
    offset_pct: Decimal | None = None
    snap: str | None = None
    quantity: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(self, "side", str(self.side).strip().upper())
        object.__setattr__(
            self, "option_type", str(self.option_type).strip().upper()
        )
        if self.side not in ("BUY", "SELL"):
            raise ValueError(f"LegPlan: side must be BUY or SELL, got {self.side!r}")
        if self.option_type not in ("CE", "PE"):
            raise ValueError(
                f"LegPlan: option_type must be CE or PE, got {self.option_type!r}"
            )
        if (self.offset_points is None) == (self.offset_pct is None):
            raise ValueError(
                "LegPlan: give exactly one of offset_points / offset_pct "
                "(0 is ATM; positive is above ATM, negative below)"
            )
        if self.offset_points is not None:
            object.__setattr__(
                self, "offset_points", _to_decimal(self.offset_points, "offset_points")
            )
        if self.offset_pct is not None:
            object.__setattr__(
                self, "offset_pct", _to_decimal(self.offset_pct, "offset_pct")
            )
        if self.snap is not None:
            snap = str(self.snap).strip().lower()
            if snap not in _SNAP_POLICIES:
                raise ValueError(
                    f"LegPlan: snap must be one of {_SNAP_POLICIES}, got {self.snap!r}"
                )
            object.__setattr__(self, "snap", snap)
        quantity = int(self.quantity)
        if quantity < 1:
            raise ValueError(f"LegPlan: quantity must be >= 1, got {quantity}")
        object.__setattr__(self, "quantity", quantity)

    @classmethod
    def from_mapping(cls, raw: Any) -> "LegPlan":
        """Build a plan from the dict a strategy declares (``type`` accepted)."""
        if isinstance(raw, LegPlan):
            return raw
        if not isinstance(raw, dict):
            raise ValueError(f"LegPlan: expected a mapping, got {type(raw).__name__}")
        data = dict(raw)
        if "type" in data and "option_type" not in data:
            data["option_type"] = data.pop("type")
        allowed = {
            "side",
            "option_type",
            "offset_points",
            "offset_pct",
            "snap",
            "quantity",
        }
        unknown = set(data) - allowed
        if unknown:
            raise ValueError(f"LegPlan: unknown key(s) {sorted(unknown)}")
        return cls(**data)

    @property
    def offset(self) -> Decimal:
        """The declared offset in whatever unit the leg uses."""
        return self.offset_points if self.offset_points is not None else self.offset_pct

    @property
    def is_pct(self) -> bool:
        return self.offset_pct is not None

    def target_strike(self, atm: Decimal) -> Decimal:
        """Un-snapped strike this leg wants, given the ATM strike."""
        if self.offset_pct is not None:
            return atm * (Decimal("1") + self.offset_pct / Decimal("100"))
        return atm + (self.offset_points or Decimal("0"))

    def describe(self) -> dict[str, Any]:
        """Audit-friendly snapshot for ``TradeIntent.metadata``."""
        return {
            "side": self.side,
            "option_type": self.option_type,
            "offset_points": (
                str(self.offset_points) if self.offset_points is not None else None
            ),
            "offset_pct": str(self.offset_pct) if self.offset_pct is not None else None,
            "snap": self.snap,
            "quantity": self.quantity,
        }


class MultiLegStructure(OptionStructure):
    """Single-expiry structure of 2-4 legs, resolved from a parameterised plan.

    The strategy owns the geometry: it declares ``legs`` in
    ``opening_structure`` (see :class:`LegPlan`) and this builder turns the
    offsets into strikes against the live chain. No offset, width or strike
    interval is baked in here — ``iron_fly`` and ``iron_condor`` are simply
    registered names for this builder, and a 3-leg structure works the same
    way by declaring three legs.

    Requires a **two-sided** chain ``{strike: {"CE": c, "PE": c}}`` — the flat
    chain cannot hold both sides at one strike.
    """

    name = "multi_leg"
    description = (
        "Parameterised single-expiry structure — 2 to 4 legs whose strikes "
        "are offsets from ATM, declared by the strategy."
    )
    min_legs = 2
    max_legs = 4
    #: Declared risk is derived from the legs (wing − credit); the plugin
    #: states the number in its ExitPlan (``max_loss_inr``).
    is_defined_risk = True

    #: Fallback plan when the caller passes none (kept empty on purpose —
    #: geometry belongs to the strategy, not to the builder).
    default_legs: tuple[LegPlan, ...] = ()

    def __init__(
        self,
        name: str | None = None,
        description: str | None = None,
        default_legs: Any = None,
    ) -> None:
        if name:
            self.name = str(name)
        if description:
            self.description = str(description)
        if default_legs is not None:
            self.default_legs = tuple(
                LegPlan.from_mapping(leg) for leg in default_legs
            )

    # -- plan / ATM ------------------------------------------------------

    def _plan(self, legs: Any) -> tuple[LegPlan, ...]:
        source = self.default_legs if legs is None else legs
        if not source:
            raise ValueError(
                f"{self.name}: no leg plan — declare 'legs' in opening_structure "
                "(offsets from ATM; nothing is hardcoded here)"
            )
        plan = tuple(LegPlan.from_mapping(leg) for leg in source)
        if len(plan) < self.min_legs or len(plan) > self.max_legs:
            raise ValueError(
                f"{self.name}: {len(plan)} leg(s) declared; this builder supports "
                f"{self.min_legs}-{self.max_legs} (single expiry)"
            )
        return plan

    @staticmethod
    def _resolve_atm_strike(
        name: str,
        view: MarketView | None,
        strikes: list[Decimal],
        chain: Any,
    ) -> Decimal:
        if not chain:
            raise ValueError(f"{name} requires a non-empty chain")
        if strikes:
            return Decimal(str(strikes[0]))
        spot = float(getattr(view, "spot_price", 0) or 0)
        candidates = sorted(Decimal(str(s)) for s, c in chain.items() if c)
        if not candidates:
            raise ValueError(f"{name} found no strikes in chain")
        if spot <= 0:
            raise ValueError(
                f"{name} requires either selected strikes or a positive spot"
            )
        spot_dec = Decimal(str(spot))
        return min(candidates, key=lambda s: abs(s - spot_dec))

    @staticmethod
    def _resolve_leg_strike(
        name: str,
        plan: LegPlan,
        atm: Decimal,
        available: list[Decimal],
        default_snap: str,
    ) -> Decimal:
        target = plan.target_strike(atm)
        snap = plan.snap or default_snap
        above = target >= atm
        if snap == "nearest":
            return min(available, key=lambda s: (abs(s - target), s))
        if snap == "outer":
            pool = [s for s in available if (s >= target if above else s <= target)]
            if not pool:
                raise ValueError(
                    f"{name}: no strike at or beyond {target} for a "
                    f"{plan.side} {plan.option_type} (outer snap) — chain ends "
                    f"at {available[0]}..{available[-1]}"
                )
            return min(pool) if above else max(pool)
        # inner — closest strike on the ATM side of the target
        pool = [s for s in available if (s <= target if above else s >= target)]
        if not pool:
            raise ValueError(
                f"{name}: no strike at or inside {target} for a "
                f"{plan.side} {plan.option_type} (inner snap)"
            )
        return max(pool) if above else min(pool)

    # -- build -----------------------------------------------------------

    def build(
        self,
        view: MarketView,
        strikes: list[Decimal],
        chain: Any,
        expiry: date,
        strategy_name: str = "",
        distance_pct: float | None = None,
        legs: Any = None,
        snap_policy: str | None = None,
    ) -> TradeIntent:
        """Resolve the declared plan into a :class:`TradeIntent`.

        ``legs`` is the strategy's plan (mappings or :class:`LegPlan`). It is
        required unless the builder was constructed with ``default_legs``.
        ``distance_pct`` is ignored — this builder has no implicit distance.
        """
        plan = self._plan(legs)
        default_snap = str(snap_policy or "outer").strip().lower()
        if default_snap not in _SNAP_POLICIES:
            raise ValueError(
                f"{self.name}: snap_policy must be one of {_SNAP_POLICIES}, "
                f"got {snap_policy!r}"
            )

        atm = self._resolve_atm_strike(self.name, view, strikes, chain)
        available = sorted(Decimal(str(s)) for s, c in chain.items() if c)

        priced: list[tuple[OptionContract, OptionLeg]] = []
        leg_records: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for leg_plan in plan:
            strike = self._resolve_leg_strike(
                self.name, leg_plan, atm, available, default_snap
            )
            contract = self._contract_at(chain, strike, leg_plan.option_type)
            leg = self._build_leg(contract, leg_plan.side, leg_plan.quantity)
            key = (str(leg.instrument_token), str(leg.side).upper())
            if key in seen:
                raise ValueError(
                    f"{self.name}: two legs resolved to {leg.trading_symbol} "
                    f"{leg.side} — use LegPlan.quantity for size, not a duplicate leg"
                )
            seen.add(key)
            priced.append((contract, leg))
            leg_records.append(
                {
                    **leg_plan.describe(),
                    "strike": str(strike),
                    "trading_symbol": leg.trading_symbol,
                    "instrument_token": leg.instrument_token,
                    "snap_used": leg_plan.snap or default_snap,
                }
            )

        return TradeIntent(
            view=view,
            structure_type=self.name,
            estimated_premium=self._estimate_net_premium(priced, view, expiry),
            legs=tuple(leg for _, leg in priced),
            expiry=expiry,
            strategy_name=strategy_name,
            is_defined_risk=self.is_defined_risk,
            metadata={
                "option_type": "BOTH",
                "structure": self.name,
                "atm_strike": str(atm),
                "snap_policy": default_snap,
                "legs": leg_records,
                "strikes": {
                    leg.trading_symbol: record["strike"]
                    for (_, leg), record in zip(priced, leg_records)
                },
            },
        )


# ---------------------------------------------------------------------------
# Structure factory
# ---------------------------------------------------------------------------

def create_structure(structure_type: str) -> OptionStructure:
    """Create a structure builder by name.

    Parameters
    ----------
    structure_type:
        One of ``"long_call"``, ``"long_put"``, ``"bull_call_spread"``,
        ``"bear_put_spread"``, ``"strangle"``, ``"long_straddle"``,
        ``"short_straddle"``, or a parameterised multi-leg name
        (``"iron_fly"``, ``"iron_condor"``, ``"broken_wing_butterfly"``,
        ``"multi_leg"``).

    The multi-leg names return an empty :class:`MultiLegStructure`: the
    geometry (offsets, widths) is declared by the strategy at build time,
    never baked in here.
    """
    structures = {
        "long_call": LongCall,
        "long_put": LongPut,
        "bull_call_spread": BullCallSpread,
        "bear_put_spread": BearPutSpread,
        "strangle": ShortStrangle,
        "long_straddle": LongStraddle,
        "short_straddle": ShortStraddle,
    }
    if structure_type in _MULTI_LEG_STRUCTURES:
        return MultiLegStructure(name=structure_type)
    cls = structures.get(structure_type)
    if cls is None:
        raise ValueError(
            f"Unknown structure_type '{structure_type}'. "
            f"Valid: {sorted(structures.keys()) + sorted(_MULTI_LEG_STRUCTURES)}"
        )
    return cls()
