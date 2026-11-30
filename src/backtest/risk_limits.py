"""Layer-1 risk limits — the Risk Gate's rulebook (Plan v2.1 §7.1, Phase 0).

Home: ``config/risk_limits.yaml``, loaded and validated once at process
start. **Fail closed:** an unreadable/invalid file raises
:class:`RiskLimitsError`; Phase 1 wires that to "option runners refuse to
spawn". The loader also performs the *overlap check*: keys that would
shadow the existing drawdown/daily-loss surfaces (``GlobalRiskConfig``,
bucket limits in ``config/forward_testing.yaml``) are refused — one
value lives in exactly one file.

This module only *loads policy*. Enforcement is the Pre-Trade Risk
Gate's job (Phase 1, evolving ``options/execution_gate.py``).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "RiskLimitsError",
    "RiskLimits",
    "PortfolioBudget",
    "DEFAULT_RISK_LIMITS_PATH",
    "load_risk_limits",
]

DEFAULT_RISK_LIMITS_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "risk_limits.yaml"
)

_SCHEMA_VERSION = 1

#: Keys owned by other surfaces; refusing them here prevents two files
#: silently disagreeing about the same limit (plan §7.1 overlap rule).
_OVERLAP_KEYS = frozenset(
    {
        "max_drawdown_pct",
        "daily_loss_limit_pct",
        "daily_loss_limit",
        "max_drawdown",
        "buckets",
        "bucket_limits",
        "global_risk",
    }
)

_TOP_LEVEL_KEYS = frozenset(
    {
        "schema_version",
        "per_trade_max_loss_inr",
        "per_runner",
        # Cumulative budget (ADR-01). Judged across open structures, not per
        # trade — a separate block precisely so the two can be reviewed apart.
        "portfolio",
        "entitlement",
        "kill_switch",
    }
)

_KNOWN_STRUCTURES = frozenset(
    {
        "long_call",
        "long_put",
        "bull_call_spread",
        "bear_put_spread",
        "straddle",
        "long_straddle",
        "short_straddle",
        "strangle",
        # Single-expiry multi-leg (2-4 legs) served by MultiLegStructure.
        "iron_fly",
        "iron_condor",
        "broken_wing_butterfly",
        "multi_leg",
        "calendar_spread",
    }
)


#: Modes a portfolio budget may run in. ``off`` computes nothing, ``shadow``
#: computes and journals but refuses nothing, ``enforce`` refuses. The same
#: three-mode ladder as the regime and chain-quality gates, for the same
#: reason: a brand-new limit must be observed before it is trusted.
_BUDGET_MODES = ("off", "shadow", "enforce")

_PORTFOLIO_KEYS = frozenset(
    {"mode", "max_loss_in_flight_inr", "max_structures_per_expiry", "pools"}
)
_POOL_KEYS = frozenset({"defined_risk_pct", "undefined_risk_pct"})


@dataclass(frozen=True)
class PortfolioBudget:
    """Cumulative risk budget across open structures (ADR-01).

    ``per_trade_max_loss_inr`` judges one opening. This judges all of them
    together: the sum of ``declared max loss x lots`` over the open book,
    charged to two separate pools so a capped condor and a naked strangle
    cannot consume each other's room.

    Values are absolute rupees on purpose: a budget that auto-inflates with
    equity would silently grow before the drawdown data exists to justify it.
    """

    max_loss_in_flight_inr: float
    max_structures_per_expiry: int
    defined_risk_pct: float = 100.0
    undefined_risk_pct: float = 40.0
    mode: str = "shadow"

    def __post_init__(self) -> None:
        mode = str(self.mode or "").strip().lower()
        if mode not in _BUDGET_MODES:
            raise RiskLimitsError(
                f"portfolio.mode must be one of {_BUDGET_MODES}, got {self.mode!r}"
            )
        object.__setattr__(self, "mode", mode)

    @property
    def enabled(self) -> bool:
        """True when the budget is computed at all (``shadow`` or ``enforce``)."""
        return self.mode != "off"

    @property
    def enforcing(self) -> bool:
        """True when a breach actually refuses the opening."""
        return self.mode == "enforce"

    def pool_inr(self, *, is_defined_risk: bool) -> float:
        """Rupee room in the pool this structure draws on."""
        pct = self.defined_risk_pct if is_defined_risk else self.undefined_risk_pct
        return float(self.max_loss_in_flight_inr) * float(pct) / 100.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "max_loss_in_flight_inr": self.max_loss_in_flight_inr,
            "max_structures_per_expiry": self.max_structures_per_expiry,
            "defined_risk_pct": self.defined_risk_pct,
            "undefined_risk_pct": self.undefined_risk_pct,
            "defined_pool_inr": self.pool_inr(is_defined_risk=True),
            "undefined_pool_inr": self.pool_inr(is_defined_risk=False),
        }


class RiskLimitsError(ValueError):
    """The risk-limits file is unreadable, invalid, or overlapping. Fail closed."""


@dataclass(frozen=True)
class RiskLimits:
    per_trade_max_loss_inr: float
    per_runner_max_lots: int
    per_runner_max_order_value_inr: float
    entitlement: dict[str, frozenset[str]]  # mode -> permitted structures
    kill_switch_engaged_on_boot: bool
    sha256: str  # of the file as loaded (stamped into spawn snapshots, §8)
    #: Cumulative budget (ADR-01); ``None`` means the file declares none,
    #: which is a legitimate state (nothing to enforce) rather than an error.
    portfolio: PortfolioBudget | None = None
    schema_version: int = _SCHEMA_VERSION

    def permitted_structures(self, mode: str) -> frozenset[str]:
        """Structures this mode may trade; an unlisted mode permits nothing."""
        return self.entitlement.get(str(mode).strip().lower(), frozenset())


def _positive(value: Any, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise RiskLimitsError(f"{name} must be a number, got {value!r}") from exc
    if number <= 0:
        raise RiskLimitsError(f"{name} must be > 0, got {value!r}")
    return number


def _parse_portfolio(raw: Any) -> PortfolioBudget | None:
    """Validate the optional ``portfolio:`` block (ADR-01 §2.2).

    Absent means "no budget declared", which is a legitimate state: there is
    nothing to enforce, so ``None`` is returned rather than a zeroed budget
    that would refuse everything. Present-but-wrong fails closed.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise RiskLimitsError("portfolio must be a mapping")
    unknown = set(raw) - _PORTFOLIO_KEYS
    if unknown:
        raise RiskLimitsError(f"unknown portfolio keys: {sorted(unknown)}")

    if "max_loss_in_flight_inr" not in raw:
        raise RiskLimitsError("portfolio requires max_loss_in_flight_inr")
    in_flight = _positive(
        raw["max_loss_in_flight_inr"], "portfolio.max_loss_in_flight_inr"
    )

    if "max_structures_per_expiry" not in raw:
        raise RiskLimitsError("portfolio requires max_structures_per_expiry")
    raw_per_expiry = raw["max_structures_per_expiry"]
    try:
        per_expiry = int(raw_per_expiry)
    except (TypeError, ValueError) as exc:
        raise RiskLimitsError(
            f"portfolio.max_structures_per_expiry must be an integer, "
            f"got {raw_per_expiry!r}"
        ) from exc
    if per_expiry < 1:
        raise RiskLimitsError(
            f"portfolio.max_structures_per_expiry must be >= 1, got {per_expiry}"
        )

    pools = raw.get("pools") or {}
    if not isinstance(pools, dict):
        raise RiskLimitsError("portfolio.pools must be a mapping")
    unknown_pools = set(pools) - _POOL_KEYS
    if unknown_pools:
        raise RiskLimitsError(f"unknown portfolio.pools keys: {sorted(unknown_pools)}")

    def _pct(value: Any, name: str) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise RiskLimitsError(f"{name} must be a number, got {value!r}") from exc
        if number <= 0 or number > 100:
            raise RiskLimitsError(f"{name} must be in (0, 100], got {value!r}")
        return number

    raw_mode = raw.get("mode", "shadow")
    if isinstance(raw_mode, bool):
        # YAML 1.1 parses a bare ``off`` as boolean false (and ``on`` as true).
        # ``false`` means off; ``true`` is refused rather than read as "on",
        # because there is no mode called on and a silent widening of a risk
        # limit is the one direction this loader must never take by accident.
        if raw_mode is False:
            raw_mode = "off"
        else:
            raise RiskLimitsError(
                "portfolio.mode parsed as boolean true — YAML reads a bare `on` "
                "as true; quote the value (mode: \"enforce\")"
            )

    return PortfolioBudget(
        max_loss_in_flight_inr=in_flight,
        max_structures_per_expiry=per_expiry,
        defined_risk_pct=_pct(
            pools.get("defined_risk_pct", 100.0), "portfolio.pools.defined_risk_pct"
        ),
        undefined_risk_pct=_pct(
            pools.get("undefined_risk_pct", 40.0), "portfolio.pools.undefined_risk_pct"
        ),
        mode=str(raw_mode),
    )


def load_risk_limits(path: str | Path | None = None) -> RiskLimits:
    """Load + validate ``config/risk_limits.yaml``. Raises RiskLimitsError."""
    limits_path = Path(path) if path is not None else DEFAULT_RISK_LIMITS_PATH
    try:
        raw_bytes = limits_path.read_bytes()
    except OSError as exc:
        raise RiskLimitsError(
            f"risk limits file unreadable at {limits_path}: {exc} — failing closed"
        ) from exc
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - PyYAML is a hard requirement
        raise RiskLimitsError("PyYAML is required to load risk limits") from exc
    try:
        data = yaml.safe_load(raw_bytes.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 — any parse failure is fail-closed
        raise RiskLimitsError(f"risk limits file is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise RiskLimitsError("risk limits file must contain a YAML mapping")

    overlap = set(data) & _OVERLAP_KEYS
    if overlap:
        raise RiskLimitsError(
            f"risk limits file may not set {sorted(overlap)}: those limits live "
            "in GlobalRiskConfig / config/forward_testing.yaml (one value, one file)"
        )
    unknown = set(data) - _TOP_LEVEL_KEYS
    if unknown:
        raise RiskLimitsError(f"unknown risk-limits keys: {sorted(unknown)}")
    if int(data.get("schema_version", 0) or 0) != _SCHEMA_VERSION:
        raise RiskLimitsError(
            f"risk limits schema_version must be {_SCHEMA_VERSION}, "
            f"got {data.get('schema_version')!r}"
        )
    if "per_trade_max_loss_inr" not in data:
        raise RiskLimitsError("risk limits require per_trade_max_loss_inr")
    per_trade = _positive(data["per_trade_max_loss_inr"], "per_trade_max_loss_inr")

    per_runner = data.get("per_runner") or {}
    if not isinstance(per_runner, dict):
        raise RiskLimitsError("per_runner must be a mapping")
    unknown_runner = set(per_runner) - {"max_lots_per_trade", "max_order_value_inr"}
    if unknown_runner:
        raise RiskLimitsError(f"unknown per_runner keys: {sorted(unknown_runner)}")
    max_lots = per_runner.get("max_lots_per_trade")
    if max_lots is None or int(max_lots) < 1:
        raise RiskLimitsError("per_runner.max_lots_per_trade must be >= 1")
    max_order = _positive(
        per_runner.get("max_order_value_inr"), "per_runner.max_order_value_inr"
    )

    entitlement_raw = data.get("entitlement")
    if not isinstance(entitlement_raw, dict) or not entitlement_raw:
        raise RiskLimitsError("entitlement must map mode -> [structures] and be non-empty")
    entitlement: dict[str, frozenset[str]] = {}
    for mode, structures in entitlement_raw.items():
        if not isinstance(structures, (list, tuple)) or not structures:
            raise RiskLimitsError(f"entitlement.{mode} must be a non-empty list")
        names = frozenset(str(s).strip().lower() for s in structures)
        bad = names - _KNOWN_STRUCTURES
        if bad:
            raise RiskLimitsError(
                f"entitlement.{mode} names unknown structures: {sorted(bad)}"
            )
        entitlement[str(mode).strip().lower()] = names

    portfolio = _parse_portfolio(data.get("portfolio"))

    kill = data.get("kill_switch") or {}
    if not isinstance(kill, dict) or set(kill) - {"engaged_on_boot"}:
        raise RiskLimitsError("kill_switch may only set engaged_on_boot")

    return RiskLimits(
        per_trade_max_loss_inr=per_trade,
        per_runner_max_lots=int(max_lots),
        per_runner_max_order_value_inr=max_order,
        entitlement=entitlement,
        kill_switch_engaged_on_boot=bool(kill.get("engaged_on_boot", False)),
        sha256=hashlib.sha256(raw_bytes).hexdigest(),
        portfolio=portfolio,
    )
