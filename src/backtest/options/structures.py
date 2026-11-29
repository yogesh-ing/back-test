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
from datetime import date
from decimal import Decimal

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

    def _require_both_sides(
        self,
        chain: Any,
        strike: Decimal,
    ) -> tuple[OptionContract, OptionContract]:
        """Fetch both CE and PE contracts at ``strike`` from a two-sided chain.

        Expects ``chain`` to be a nested dict ``{strike: {"CE": c, "PE": c}}``.
        """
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
            metadata={
                "strike": str(strike),
                "option_type": "CE",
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

        ``chain`` accepts both shapes: the flat ``{strike: contract}``
        (single-side chains — contract used as-is) and the two-sided nested
        ``{strike: {"CE": c, "PE": c}}`` (the bridge's BOTH path). Selects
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
# Iron Condor — true 4-leg defined-risk (sells OTM, buys further OTM wings)
# ---------------------------------------------------------------------------

class IronCondor(OptionStructure):
    """Iron condor — sell OTM call + OTM put, buy further OTM wings.

    Legs (NIFTY spot 25000, step 50, strikes picked sorted ascending [s0,s1,s2,s3]):
      1. BUY  s0 PE  (lowest strike, further OTM put wing)
      2. SELL s1 PE  (OTM put near ATM)
      3. SELL s2 CE  (OTM call near ATM)
      4. BUY  s3 CE  (highest strike, further OTM call wing)

    The two short legs collect the credit; the two long wings cap the loss.
    Max loss = (wing_width - net_credit) × lot_size × lots, clamped >= 0.

    Requires a two-sided chain ``{strike: {"CE": c, "PE": c}}``.
    """

    name = "iron_condor"
    description = (
        "Iron condor — sell OTM strangle, buy further OTM wings for defined risk."
    )
    min_legs = 4
    max_legs = 4

    def build(
        self,
        view: MarketView,
        strikes: list[Decimal],
        chain: Any,
        expiry: date,
        strategy_name: str = "",
        distance_pct: float | None = None,
    ) -> TradeIntent:
        if len(strikes) < 4:
            raise ValueError("IronCondor requires exactly 4 strikes")
        # Strikes come back sorted ascending: [long_put_wing, short_put,
        # short_call, long_call_wing].
        long_put_strike, short_put_strike, short_call_strike, long_call_strike = (
            Decimal(str(s)) for s in strikes[:4]
        )

        _, long_put_contract = self._require_both_sides(chain, long_put_strike)
        _, put_contract = self._require_both_sides(chain, short_put_strike)
        call_contract, _ = self._require_both_sides(chain, short_call_strike)
        long_call_contract, _ = self._require_both_sides(chain, long_call_strike)

        long_put_leg = self._build_leg(long_put_contract, "BUY")
        short_put_leg = self._build_leg(put_contract, "SELL")
        short_call_leg = self._build_leg(call_contract, "SELL")
        long_call_leg = self._build_leg(long_call_contract, "BUY")

        return TradeIntent(
            view=view,
            structure_type="iron_condor",
            estimated_premium=self._estimate_net_premium(
                [
                    (long_put_contract, long_put_leg),
                    (put_contract, short_put_leg),
                    (call_contract, short_call_leg),
                    (long_call_contract, long_call_leg),
                ],
                view,
                expiry,
            ),
            legs=(long_put_leg, short_put_leg, short_call_leg, long_call_leg),
            expiry=expiry,
            strategy_name=strategy_name,
            metadata={
                "long_put_strike": str(long_put_strike),
                "short_put_strike": str(short_put_strike),
                "short_call_strike": str(short_call_strike),
                "long_call_strike": str(long_call_strike),
                "short_offset_points": str(
                    abs(short_call_strike - short_put_strike) / 2
                    if short_call_strike != short_put_strike
                    else 0
                ),
                "wing_width_points": str(
                    abs(long_call_strike - short_call_strike)
                ),
                "option_type": "BOTH",
                "strikes": {
                    long_put_leg.trading_symbol: str(long_put_strike),
                    short_put_leg.trading_symbol: str(short_put_strike),
                    short_call_leg.trading_symbol: str(short_call_strike),
                    long_call_leg.trading_symbol: str(long_call_strike),
                },
            },
        )


# ---------------------------------------------------------------------------
# Iron Butterfly — 4-leg defined-risk (buys ATM straddle, sells OTM wings)
# ---------------------------------------------------------------------------

class IronButterfly(OptionStructure):
    """Iron butterfly — buy ATM call + ATM put, sell further OTM wings.

    Legs (NIFTY spot 25000, strikes picked sorted ascending [s0,s1,s2,s3]):
      1. BUY  s1 CE  (lower-middle, ATM-ish call)
      2. BUY  s2 PE  (upper-middle, ATM-ish put)
      3. SELL s3 CE  (highest, OTM call wing)
      4. SELL s0 PE  (lowest, OTM put wing)

    Net debit at entry. Max profit = (wing_width - net_debit) × lot_size × lots,
    max loss = net_debit × lot_size × lots.

    Requires a two-sided chain ``{strike: {"CE": c, "PE": c}}``.
    """

    name = "iron_butterfly"
    description = (
        "Iron butterfly — buy ATM straddle, sell OTM wings for defined-risk "
        "neutral exposure."
    )
    min_legs = 4
    max_legs = 4

    def build(
        self,
        view: MarketView,
        strikes: list[Decimal],
        chain: Any,
        expiry: date,
        strategy_name: str = "",
        distance_pct: float | None = None,
    ) -> TradeIntent:
        if len(strikes) < 4:
            raise ValueError("IronButterfly requires exactly 4 strikes")
        # Strikes come back sorted ascending:
        # [short_put_wing, long_call_atm, long_put_atm, short_call_wing].
        short_put_wing_strike, long_call_strike, long_put_strike, short_call_wing_strike = (
            Decimal(str(s)) for s in strikes[:4]
        )

        call_contract, _ = self._require_both_sides(chain, long_call_strike)
        _, put_contract = self._require_both_sides(chain, long_put_strike)
        short_call_wing_contract, _ = self._require_both_sides(
            chain, short_call_wing_strike
        )
        _, short_put_wing_contract = self._require_both_sides(
            chain, short_put_wing_strike
        )

        long_call_leg = self._build_leg(call_contract, "BUY")
        long_put_leg = self._build_leg(put_contract, "BUY")
        short_call_leg = self._build_leg(short_call_wing_contract, "SELL")
        short_put_leg = self._build_leg(short_put_wing_contract, "SELL")

        return TradeIntent(
            view=view,
            structure_type="iron_butterfly",
            estimated_premium=self._estimate_net_premium(
                [
                    (call_contract, long_call_leg),
                    (put_contract, long_put_leg),
                    (short_call_wing_contract, short_call_leg),
                    (short_put_wing_contract, short_put_leg),
                ],
                view,
                expiry,
            ),
            legs=(long_call_leg, long_put_leg, short_call_leg, short_put_leg),
            expiry=expiry,
            strategy_name=strategy_name,
            metadata={
                "atm_strike": str(long_call_strike),
                "wing_strike_call": str(short_call_wing_strike),
                "wing_strike_put": str(short_put_wing_strike),
                "wing_width_points": str(
                    abs(short_call_wing_strike - long_call_strike)
                ),
                "option_type": "BOTH",
                "strikes": {
                    long_call_leg.trading_symbol: str(long_call_strike),
                    long_put_leg.trading_symbol: str(long_put_strike),
                    short_call_leg.trading_symbol: str(short_call_wing_strike),
                    short_put_leg.trading_symbol: str(short_put_wing_strike),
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
        ``"short_straddle"``, ``"iron_condor"``, ``"iron_butterfly"``.
    """
    structures = {
        "long_call": LongCall,
        "long_put": LongPut,
        "bull_call_spread": BullCallSpread,
        "bear_put_spread": BearPutSpread,
        "strangle": ShortStrangle,
        "long_straddle": LongStraddle,
        "short_straddle": ShortStraddle,
        "iron_condor": IronCondor,
        "iron_butterfly": IronButterfly,
    }
    cls = structures.get(structure_type)
    if cls is None:
        raise ValueError(
            f"Unknown structure_type '{structure_type}'. "
            f"Valid: {sorted(structures.keys())}"
        )
    return cls()
