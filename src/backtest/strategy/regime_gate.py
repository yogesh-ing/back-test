"""Entry-time regime **level** gate — refuse, don't just react.

The intelligence layer already watches the regime for *transitions*: a VIX
regime change, an IV/RV dislocation or a trend alert pauses new entries
(**on change**). That is the wrong shape for a structure deployed into a
market that was already hostile when it was switched on — nothing changes, so
nothing fires, and a condor opens into VIX 45 or a trending tape.

This module is the missing half: it reads the regime *level* at the moment of
entry and answers one question — may this strategy open now?

Three modes, so no one has to guess what it costs:

``off``
    No gate. Entries pass, and the decision is still recorded with mode
    ``off`` so the audit trail is never silent.
``shadow``
    Evaluate fully, log and record every refusal that *would* have happened,
    but never block. This is how the thresholds get calibrated on real data
    before they are trusted with capital.
``enforce``
    Block the entry.

Axes are the ones the intelligence layer actually computes, from
``PortfolioIntelligence.regime_snapshot()``: the **VIX level**, the **trend**
factor (benchmark vs its long SMA) and the **IV/RV edge**. There is no ADX in
this codebase — inventing one here would be a second, differently-calibrated
trend definition, so the trend *factor* stands in for it and the parameter is
named accordingly.

A missing axis is never a silent pass in ``enforce`` mode: it is reported in
``notes`` (and in the decision dict) so a "gate is on" claim can be checked
against what it could actually see. ``require_data`` upgrades "missing" to a
refusal when a strategy genuinely cannot be judged blind.

Pure functions over plain inputs; the only I/O is :func:`current_levels`,
which is a guarded lookup and returns ``None`` when intelligence is disabled.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional

logger = logging.getLogger(__name__)

#: Valid gate modes, weakest to strongest.
GATE_MODES = ("off", "shadow", "enforce")

#: Refusal reasons (stable strings — they land in audit rows and the UI).
REASON_NO_DATA = "regime_data_unavailable"
REASON_VIX_LOW = "vix_below_band"
REASON_VIX_HIGH = "vix_above_band"
REASON_TREND = "trending_market"
REASON_IV_RV = "iv_rv_below_min"


@dataclass(frozen=True)
class RegimeLevels:
    """A point-in-time read of the axes a gate can judge.

    Every field is optional on purpose: a missing reading is *unknown*, and
    the decision says so instead of guessing a neutral value.
    """

    vix: Optional[float] = None
    trend: Optional[str] = None
    iv_rv_status: Optional[str] = None
    iv_rv_edge: Optional[float] = None
    source: str = "none"

    def as_dict(self) -> dict[str, Any]:
        return {
            "vix": self.vix,
            "trend": self.trend,
            "iv_rv_status": self.iv_rv_status,
            "iv_rv_edge": self.iv_rv_edge,
            "source": self.source,
        }


@dataclass(frozen=True)
class GateDecision:
    """Outcome of one entry check — always inspectable, never just a bool."""

    allowed: bool
    mode: str
    reasons: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    observed: Mapping[str, Any] = field(default_factory=dict)

    @property
    def refused(self) -> bool:
        """True when a refusal was *detected* (even if shadow mode let it pass)."""
        return bool(self.reasons)

    @property
    def blocked(self) -> bool:
        """True when the entry is actually stopped."""
        return not self.allowed

    def as_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "blocked": self.blocked,
            "mode": self.mode,
            "refused": self.refused,
            "reasons": list(self.reasons),
            "notes": list(self.notes),
            "observed": dict(self.observed),
        }


@dataclass(frozen=True)
class RegimeGate:
    """Thresholds one strategy declares for its own entry."""

    mode: str = "enforce"
    vix_min: Optional[float] = None
    vix_max: Optional[float] = None
    block_trending: bool = True
    iv_rv_min_edge: Optional[float] = None
    require_data: bool = False

    def __post_init__(self) -> None:
        mode = str(self.mode or "off").strip().lower()
        if mode not in GATE_MODES:
            raise ValueError(
                f"RegimeGate: mode must be one of {GATE_MODES}, got {self.mode!r}"
            )
        object.__setattr__(self, "mode", mode)
        if (
            self.vix_min is not None
            and self.vix_max is not None
            and float(self.vix_min) > float(self.vix_max)
        ):
            raise ValueError(
                "RegimeGate: vix_min "
                f"({self.vix_min}) is above vix_max ({self.vix_max})"
            )

    def evaluate(self, levels: Optional[RegimeLevels]) -> GateDecision:
        """Judge ``levels``; return the full decision, not a bare boolean."""
        if self.mode == "off":
            return GateDecision(
                allowed=True,
                mode="off",
                notes=("gate off",),
                observed=(levels or RegimeLevels()).as_dict(),
            )

        levels = levels or RegimeLevels(source="none")
        observed = levels.as_dict()
        reasons: list[str] = []
        notes: list[str] = []

        if levels.source == "none" and levels.vix is None and levels.trend is None:
            notes.append("no regime data")
            if self.require_data:
                reasons.append(REASON_NO_DATA)
        else:
            reasons.extend(self._vix_reasons(levels, notes))
            reasons.extend(self._trend_reasons(levels, notes))
            reasons.extend(self._iv_rv_reasons(levels, notes))

        if self.mode == "shadow" and reasons:
            notes.append("shadow: would refuse " + ",".join(reasons))
            return GateDecision(
                allowed=True,
                mode="shadow",
                reasons=tuple(reasons),
                notes=tuple(notes),
                observed=observed,
            )
        return GateDecision(
            allowed=not reasons,
            mode=self.mode,
            reasons=tuple(reasons),
            notes=tuple(notes),
            observed=observed,
        )

    # -- axes ------------------------------------------------------------

    def _vix_reasons(self, levels: RegimeLevels, notes: list[str]) -> list[str]:
        if self.vix_min is None and self.vix_max is None:
            return []
        if levels.vix is None:
            notes.append("vix unavailable")
            return [REASON_NO_DATA] if self.require_data else []
        if self.vix_min is not None and levels.vix < float(self.vix_min):
            return [REASON_VIX_LOW]
        if self.vix_max is not None and levels.vix > float(self.vix_max):
            return [REASON_VIX_HIGH]
        return []

    def _trend_reasons(self, levels: RegimeLevels, notes: list[str]) -> list[str]:
        if not self.block_trending:
            return []
        if levels.trend is None:
            notes.append("trend unavailable")
            return [REASON_NO_DATA] if self.require_data else []
        # ``up`` / ``down`` are the factor's trending states; ``range`` and
        # ``unknown`` are not trends.
        if levels.trend in ("up", "down"):
            return [REASON_TREND]
        return []

    def _iv_rv_reasons(self, levels: RegimeLevels, notes: list[str]) -> list[str]:
        if self.iv_rv_min_edge is None:
            return []
        if levels.iv_rv_edge is None:
            notes.append("iv_rv unavailable")
            return [REASON_NO_DATA] if self.require_data else []
        if levels.iv_rv_edge < float(self.iv_rv_min_edge):
            return [REASON_IV_RV]
        return []


# ---------------------------------------------------------------------------
# Snapshot -> levels
# ---------------------------------------------------------------------------


def _factor_status_value(factors: Any, key: str) -> tuple[Optional[str], Optional[float]]:
    """Pull ``(status, value)`` for one factor from dataclasses or plain dicts."""
    for factor in factors or ():
        if isinstance(factor, Mapping):
            if factor.get("key") == key:
                return factor.get("status"), factor.get("value")
        elif getattr(factor, "key", None) == key:
            return getattr(factor, "status", None), getattr(factor, "value", None)
    return None, None


def levels_from_snapshot(snapshot: Optional[Mapping[str, Any]]) -> RegimeLevels:
    """Read gate levels out of ``PortfolioIntelligence.regime_snapshot()``.

    A ``vix`` reported while the regime is ``unknown`` is a stale or absent
    reading, so it is dropped rather than trusted — the same rule the regime
    card applies when it computes strategy fit.
    """
    if not snapshot:
        return RegimeLevels()
    regime = snapshot.get("regime")
    vix = snapshot.get("vix")
    if regime in (None, "unknown", "unavailable"):
        vix = None
    trend, _ = _factor_status_value(snapshot.get("factors"), "trend")
    iv_rv_status, iv_rv_value = _factor_status_value(snapshot.get("factors"), "iv_rv")
    return RegimeLevels(
        vix=float(vix) if vix is not None else None,
        trend=trend,
        iv_rv_status=iv_rv_status,
        iv_rv_edge=float(iv_rv_value) if iv_rv_value is not None else None,
        source="intelligence:regime_snapshot",
    )


def levels_from_intelligence(service: Any) -> Optional[RegimeLevels]:
    """Adapter for a live ``PortfolioIntelligence`` instance."""
    if service is None or not hasattr(service, "regime_snapshot"):
        return None
    try:
        return levels_from_snapshot(service.regime_snapshot())
    except Exception:  # noqa: BLE001 — a broken feed must not block trading here
        logger.debug("[regime-gate] snapshot failed", exc_info=True)
        return None


# ---------------------------------------------------------------------------
# Provider: where the levels come from
# ---------------------------------------------------------------------------

_levels_provider: Optional[Callable[[], Optional[RegimeLevels]]] = None


def register_levels_provider(
    provider: Optional[Callable[[], Optional[RegimeLevels]]]
) -> None:
    """Point the gate at a level source (``None`` restores the default lookup).

    The default lookup reaches the portfolio manager's intelligence service;
    tests and backtests register their own instead of standing up a manager.
    """
    global _levels_provider
    _levels_provider = provider


def current_levels() -> Optional[RegimeLevels]:
    """Levels right now — ``None`` when no regime feed is available."""
    if _levels_provider is not None:
        return _levels_provider()
    try:
        # ``peek_`` on purpose: building a manager (feeds, restored state,
        # booked capital) as a side effect of asking for a VIX level would be
        # a much bigger act than a gate should ever perform.
        from backtest.forward.portfolio_manager import peek_portfolio_manager

        manager = peek_portfolio_manager()
    except Exception:  # noqa: BLE001 — no manager, no feed, no gate data
        return None
    if manager is None:
        return None
    return levels_from_intelligence(getattr(manager, "intelligence", None))


# ---------------------------------------------------------------------------
# Strategy -> gate -> decision
# ---------------------------------------------------------------------------


def gate_from_strategy(strategy: Any) -> RegimeGate:
    """Build the gate a strategy declared, falling back to its ``regime_vix_range``.

    A strategy that never mentions the gate stays ``enforce`` on its declared
    VIX band and the trend axis: a declared band is a promise, and the point of
    this module is to hold it at entry time.
    """
    band = getattr(strategy, "regime_vix_range", None) or ()
    band_min = band_max = None
    if isinstance(band, (tuple, list)) and len(band) == 2:
        band_min, band_max = band
    vix_min = getattr(strategy, "regime_vix_min", None)
    vix_max = getattr(strategy, "regime_vix_max", None)
    return RegimeGate(
        mode=getattr(strategy, "regime_gate_mode", "enforce") or "off",
        vix_min=float(vix_min) if vix_min is not None else (
            float(band_min) if band_min is not None else None
        ),
        vix_max=float(vix_max) if vix_max is not None else (
            float(band_max) if band_max is not None else None
        ),
        block_trending=bool(getattr(strategy, "block_trending_market", True)),
        iv_rv_min_edge=getattr(strategy, "iv_rv_min_edge", None),
        require_data=bool(getattr(strategy, "regime_require_data", False)),
    )


def evaluate_entry(
    strategy: Any, levels: Optional[RegimeLevels] = None
) -> GateDecision:
    """Full entry decision for ``strategy``; records it on the instance."""
    gate = gate_from_strategy(strategy)
    if levels is None and gate.mode != "off":
        levels = current_levels()
    decision = gate.evaluate(levels)
    try:
        strategy.last_regime_decision = decision.as_dict()
    except Exception:  # noqa: BLE001 — record-keeping never blocks an entry
        pass
    if decision.blocked:
        logger.warning(
            "[regime-gate] %s entry blocked: %s (observed=%s)",
            getattr(strategy, "name", strategy),
            ",".join(decision.reasons),
            decision.as_dict()["observed"],
        )
    elif decision.refused:
        logger.info(
            "[regime-gate] %s entry allowed by shadow mode: would refuse %s",
            getattr(strategy, "name", strategy),
            ",".join(decision.reasons),
        )
    return decision


def entry_allowed(strategy: Any) -> bool:
    """Convenience for plugins: may this strategy open an entry right now?"""
    return evaluate_entry(strategy).allowed
