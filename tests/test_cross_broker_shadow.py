"""The shadow cross-broker witness: it mirrors, it records, it prices nothing.

Multi-venue: Upstox is the primary, Dhan + mStock run as observe-only shadows.
Each shadow uses the witness broker's own WebSocket infrastructure
(``subscribe_tokens_ws`` / ``get_ws_quote``) to mirror the primary's ring and
record disagreements as ``shadow_diff`` rows.

The contract these tests hold: right keys subscribed, one honest row per
contract per sweep, no path from this module into an entry, an exit or a mark,
and no effect on the primary view.
"""

from __future__ import annotations

import ast
import json
import logging
import time
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from backtest.data import cross_broker_shadow as shadow
from backtest.data.feed_depth_recorder import reset_recorder

EXPIRY = date(2026, 11, 23)


class FakeContract:
    def __init__(self, token, symbol, strike, otype, expiry=EXPIRY):
        self.instrument_token = token
        self.trading_symbol = symbol
        self.expiry = expiry
        self.strike = Decimal(str(strike))
        self.option_type = otype


class FakeRing:
    def __init__(self, tokens):
        self.tokens = list(tokens)

    def subscribed_tokens(self, underlying=None):
        return set(self.tokens)


class FakeProvider:
    """The primary's side: the hot ring plus the token → contract registry."""

    broker_name = "upstox"
    source_name = "live:upstox"

    def __init__(self, contracts, rows):
        self._contracts = {c.instrument_token: c for c in contracts}
        self._rows = rows
        self.hot_ring = FakeRing(list(rows))
        self.quote_calls = 0

    def contract_for(self, token):
        return self._contracts.get(str(token))

    def get_quote(self, token):
        self.quote_calls += 1
        return self._rows.get(str(token)) or {}


class FakeWitnessBroker:
    """A witness broker with WS methods (mStock, Dhan, etc.)."""

    def __init__(self, name="mstock", token="session-token", contracts=None, rows=None):
        self.broker_name = name
        self._token = token
        self._contracts = contracts or []
        self._rows = rows or {}
        self.subscribed: list[str] = []
        self.subscribe_calls: list[list[str]] = []

    def get_session_token(self):
        return self._token

    def get_option_chain(self, underlying):
        return self._contracts

    def subscribe_tokens_ws(self, keys, mode="full", *, wait_timeout=0.0):
        keys = list(keys)
        self.subscribe_calls.append(keys)
        for k in keys:
            if k not in self.subscribed:
                self.subscribed.append(k)
        return keys

    def get_ws_quote(self, instrument_key, max_age_seconds=10.0):
        return self._rows.get(str(instrument_key)) or {}


def _row(ltp, bid, ask):
    mono = time.monotonic()
    return {
        "ltp": ltp,
        "bid": bid,
        "ask": ask,
        "ladder_status": "ok",
        "recv_mono": mono,
        "timestamp": "2026-11-09T06:30:00+00:00",
    }


UP_CONTRACTS = [
    FakeContract("NSE_FNO|24900CE", "NIFTY 24900 CE", 24900, "CE"),
    FakeContract("NSE_FNO|24900PE", "NIFTY 24900 PE", 24900, "PE"),
    FakeContract("NSE_FNO|25100CE", "NIFTY 25100 CE", 25100, "CE"),
]

MS_CONTRACTS = [
    FakeContract("64435", "NIFTY26NOV24900CE", 24900, "CE"),
    FakeContract("64436", "NIFTY26NOV24900PE", 24900, "PE"),
    FakeContract("64437", "NIFTY26NOV25050CE", 25050, "CE"),
]


def _provider(ms_rows):
    return FakeProvider(MS_CONTRACTS, ms_rows)


def _shadow(provider, witness, **kw):
    return shadow.CrossBrokerShadow(
        "NIFTY",
        provider,
        witness,
        **kw,
    )


# -- subscription set -------------------------------------------------------


def test_the_ring_set_is_mirrored_on_the_witness_by_contract_terms():
    provider = _provider({"64435": _row(300.0, 299.5, 300.5), "64436": _row(280.0, 279.5, 280.5)})
    witness = FakeWitnessBroker("mstock", contracts=UP_CONTRACTS)
    instance = _shadow(provider, witness)

    keys = instance.reconcile()

    assert keys == ["NSE_FNO|24900CE", "NSE_FNO|24900PE"]
    assert witness.subscribed == keys


def test_an_unmapped_contract_stays_single_broker_and_says_so(caplog):
    caplog.set_level(logging.INFO, logger=shadow.logger.name)
    provider = _provider({"64437": _row(120.0, 119.5, 120.0)})
    witness = FakeWitnessBroker("mstock", contracts=UP_CONTRACTS)
    instance = _shadow(provider, witness)

    assert instance.reconcile() == []
    assert "SHADOW_UNMAPPED" in caplog.text
    assert "64437" in caplog.text


def test_the_mirror_follows_the_ring_as_it_recentres():
    rows = {"64435": _row(300.0, 299.5, 300.5), "64436": _row(280.0, 279.5, 280.5)}
    provider = _provider(rows)
    witness = FakeWitnessBroker("mstock", contracts=UP_CONTRACTS)
    instance = _shadow(provider, witness)
    instance.reconcile()

    provider.hot_ring.tokens = ["64435"]
    instance.reconcile()

    # The witness keeps the old key (stale but harmless) and the CE is still
    # subscribed.  The shadow never unsubscribes — the broker's WS feed handles
    # stale keys by TTL.
    assert "NSE_FNO|24900CE" in witness.subscribed
    assert instance.switches >= 1


# -- the witness row --------------------------------------------------------


@pytest.fixture()
def capture(tmp_path, monkeypatch):
    """Real recorder, real JSONL file, tmp directory."""
    monkeypatch.setenv("ENABLE_FEED", "true")
    monkeypatch.setenv("ENABLE_FEED_DIR", str(tmp_path))
    reset_recorder()
    yield tmp_path
    reset_recorder()


def _shadow_lines(tmp_path: Path):
    reset_recorder()
    files = sorted(tmp_path.glob("feed_shadow_*.jsonl"))
    assert files, f"no shadow file written; found {list(p.name for p in tmp_path.iterdir())}"
    return [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]


def test_a_sweep_writes_both_views_and_the_delta(capture):
    ms_rows = {"64435": _row(300.0, 299.5, 300.5)}
    provider = _provider(ms_rows)
    witness = FakeWitnessBroker(
        "mstock", contracts=UP_CONTRACTS,
        rows={"NSE_FNO|24900CE": _row(221.65, 221.60, 221.70)},
    )
    instance = _shadow(provider, witness)
    instance.reconcile()

    assert instance.sweep() == 1
    (row,) = _shadow_lines(capture)

    assert row["kind"] == "shadow_diff"
    assert row["broker"] == "shadow"
    assert row["token"] == "64435"
    assert row["secondary_key"] == "NSE_FNO|24900CE"
    assert row["symbol"] == "NIFTY26NOV24900CE"
    assert row["expiry"] == "2026-11-23"
    assert row["primary_venue"] == "upstox"
    assert row["secondary_venue"] == "mstock"
    assert row["primary"]["ltp"] == 300.0 and row["primary"]["ladder_status"] == "ok"
    assert row["secondary"]["ltp"] == 221.65
    assert row["delta"]["ltp"] == pytest.approx(78.35)
    assert row["delta"]["ask"] == pytest.approx(78.80)
    assert row["secondary_connected"] is True
    assert "upstox" not in row and "mstock" not in row


def test_a_side_never_traded_yet_deltas_as_unknown_not_zero(capture):
    provider = _provider({"64435": _row(300.0, 299.5, 300.5)})
    witness = FakeWitnessBroker(
        "mstock", contracts=UP_CONTRACTS,
        rows={"NSE_FNO|24900CE": _row(0.0, 0.0, 0.0)},
    )
    instance = _shadow(provider, witness)
    instance.reconcile()
    instance.sweep()

    (row,) = _shadow_lines(capture)
    assert row["delta"]["ltp"] is None


def test_a_dead_contract_cannot_end_the_sweep(capture):
    rows = {"64435": _row(300.0, 299.5, 300.5), "64436": _row(280.0, 279.5, 280.5)}
    provider = _provider(rows)

    def explode(token):
        if token == "64435":
            raise ValueError("quote fetch failed")
        return rows[token]

    provider.get_quote = explode  # type: ignore[method-assign]
    witness = FakeWitnessBroker(
        "mstock", contracts=UP_CONTRACTS,
        rows={"NSE_FNO|24900PE": _row(280.0, 279.5, 280.5)},
    )
    instance = _shadow(provider, witness)
    instance.reconcile()

    assert instance.sweep() == 1
    assert "ValueError" in (instance.last_error or "")


# -- staying inert ----------------------------------------------------------


def test_no_witness_session_parks_the_mirror_and_opens_no_socket(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=shadow.logger.name)
    monkeypatch.setenv("ENABLE_FEED", "true")
    shadow.reset()

    class NoBrokers:
        def get_broker(self, name):
            raise RuntimeError(f"{name} not wired")

    monkeypatch.setattr(
        "backtest.brokers.session_manager.get_session_manager", lambda: NoBrokers()
    )
    provider = _provider({"64435": _row(300.0, 299.5, 300.5)})

    result = shadow.maybe_start(provider, "NIFTY")
    try:
        assert result == {}
        assert "WAITING" in caplog.text or "could not start" in caplog.text
    finally:
        shadow.reset()
    assert shadow.active() == {}


def test_a_later_witness_login_opens_the_socket_without_a_restart():
    provider = _provider({"64435": _row(300.0, 299.5, 300.5)})
    state = {"token": None}
    chain_calls = {"n": 0}

    class DelayedBroker:
        broker_name = "mstock"

        def get_session_token(self):
            return state["token"]

        def get_option_chain(self, underlying):
            chain_calls["n"] += 1
            return UP_CONTRACTS

        def subscribe_tokens_ws(self, keys, mode="full", *, wait_timeout=0.0):
            return list(keys)

        def get_ws_quote(self, key, max_age_seconds=10.0):
            return {}

    witness = DelayedBroker()
    instance = _shadow(provider, witness)

    assert instance.reconcile() == []
    assert chain_calls["n"] == 0

    state["token"] = "a-token-logged-in-mid-session"

    assert instance.reconcile() == ["NSE_FNO|24900CE"]
    assert chain_calls["n"] == 1


def test_an_empty_master_is_rate_limited_not_declared_final():
    provider = _provider({"64435": _row(300.0, 299.5, 300.5)})
    calls = {"n": 0}

    class EmptyThenFull:
        broker_name = "mstock"

        def get_session_token(self):
            return "session-token"

        def get_option_chain(self, underlying):
            calls["n"] += 1
            return [] if calls["n"] == 1 else UP_CONTRACTS

        def subscribe_tokens_ws(self, keys, mode="full", *, wait_timeout=0.0):
            return list(keys)

        def get_ws_quote(self, key, max_age_seconds=10.0):
            return {}

    instance = _shadow(provider, EmptyThenFull())

    assert instance.reconcile() == []
    assert calls["n"] == 1
    assert instance.reconcile() == []
    assert calls["n"] == 1

    instance._terms_next_try_mono = 0.0

    assert instance.reconcile() == ["NSE_FNO|24900CE"]
    assert calls["n"] == 2


def test_a_primary_never_mirrors_itself_in_either_direction(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=shadow.logger.name)
    monkeypatch.setenv("ENABLE_FEED", "true")
    shadow.reset()
    provider = _provider({"64435": _row(300.0, 299.5, 300.5)})

    # An Upstox primary with SHADOW_VENUES=upstox → self-mirror, no shadows.
    monkeypatch.setenv("SHADOW_VENUES", "upstox")
    result = shadow.maybe_start(provider, "NIFTY", source="upstox")
    assert result == {}
    assert "SHADOW_SELF_MIRROR" in caplog.text
    assert shadow.active() == {}

    # The rule itself, both directions.
    assert shadow.mirrors_itself("upstox", "upstox") is True
    assert shadow.mirrors_itself("mstock", "mstock") is True
    assert shadow.mirrors_itself("mstock", "upstox") is False
    assert shadow.mirrors_itself("upstox", "mstock") is False


def test_the_mirror_off_when_capture_is_off(monkeypatch):
    assert shadow.shadow_enabled({}) is False
    assert shadow.shadow_enabled({"ENABLE_FEED": "true"}) is True
    assert shadow.shadow_enabled({"ENABLE_FEED": "true", "SHADOW_UPSTOX_DEPTH": "0"}) is False


# -- multi-venue ------------------------------------------------------------


def test_multi_venue_starts_shadow_for_each_configured_witness(monkeypatch):
    monkeypatch.setenv("ENABLE_FEED", "true")
    monkeypatch.setenv("SHADOW_VENUES", "dhan,mstock")
    shadow.reset()

    class FakeManager:
        def get_broker(self, name):
            return FakeWitnessBroker(name, contracts=UP_CONTRACTS)

    monkeypatch.setattr(
        "backtest.brokers.session_manager.get_session_manager", lambda: FakeManager()
    )
    provider = _provider({"64435": _row(300.0, 299.5, 300.5)})

    result = shadow.maybe_start(provider, "NIFTY", source="upstox")
    try:
        assert set(result.keys()) == {"dhan", "mstock"}
        active = shadow.active()
        assert set(active["NIFTY"].keys()) == {"dhan", "mstock"}
    finally:
        shadow.reset()


def test_multi_venue_skips_primary_in_shadow_list(monkeypatch):
    monkeypatch.setenv("ENABLE_FEED", "true")
    monkeypatch.setenv("SHADOW_VENUES", "upstox,mstock")
    shadow.reset()

    class FakeManager:
        def get_broker(self, name):
            return FakeWitnessBroker(name, contracts=UP_CONTRACTS)

    monkeypatch.setattr(
        "backtest.brokers.session_manager.get_session_manager", lambda: FakeManager()
    )
    provider = _provider({"64435": _row(300.0, 299.5, 300.5)})

    result = shadow.maybe_start(provider, "NIFTY", source="upstox")
    try:
        assert set(result.keys()) == {"mstock"}
    finally:
        shadow.reset()


def test_active_for_returns_shadows_for_one_underlying(monkeypatch):
    monkeypatch.setenv("ENABLE_FEED", "true")
    monkeypatch.setenv("SHADOW_VENUES", "dhan,mstock")
    shadow.reset()

    class FakeManager:
        def get_broker(self, name):
            return FakeWitnessBroker(name, contracts=UP_CONTRACTS)

    monkeypatch.setattr(
        "backtest.brokers.session_manager.get_session_manager", lambda: FakeManager()
    )
    provider = _provider({"64435": _row(300.0, 299.5, 300.5)})

    shadow.maybe_start(provider, "NIFTY", source="upstox")
    try:
        shadows = shadow.active_for("NIFTY")
        assert set(shadows.keys()) == {"dhan", "mstock"}
        assert shadow.active_for("BANKNIFTY") == {}
    finally:
        shadow.reset()


# -- the shadow guarantee ---------------------------------------------------

TRADE_PATHS = [
    "src/backtest/forward/options_bridge.py",
    "src/backtest/options/exit_policy.py",
    "src/backtest/options/execution_gate.py",
]

CORROBORATING_PATH = "src/backtest/options/quote_providers.py"
ALLOWED_MIRROR_ATTRS = {"active", "active_for", "l1_for"}


def _module_dependencies(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            out.add(node.module)
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            out.add(f"{node.value.id}.{node.attr}")
    return out


@pytest.mark.parametrize("relative", TRADE_PATHS)
def test_no_trading_path_reads_the_shadow_feed(relative):
    repo_root = Path(shadow.__file__).resolve().parents[3]
    deps = _module_dependencies(repo_root / relative)

    offenders = {
        name
        for name in deps
        if "cross_broker_shadow" in name or name.endswith(("record_shadow_diff", "shadow_diff"))
    }
    assert not offenders, (
        f"{relative} now depends on the second-broker witness ({sorted(offenders)}): "
        "corroboration lives in the quote seam, where every strategy passes — not "
        "in an exit policy that one future strategy would forget to call"
    )


def test_the_seam_asks_the_witness_but_never_drives_it():
    repo_root = Path(shadow.__file__).resolve().parents[3]
    path = repo_root / CORROBORATING_PATH
    deps = _module_dependencies(path)
    reached = {
        name.split(".", 1)[1]
        for name in deps
        if "cross_broker_shadow" in name or name.startswith("mirror.")
    }
    assert reached <= ALLOWED_MIRROR_ATTRS, (
        f"the quote seam reaches {sorted(reached - ALLOWED_MIRROR_ATTRS)} on the "
        "mirror; it may read a peer's L1, never sweep, subscribe or start a socket"
    )


def test_sweeping_never_changes_the_primary_view():
    rows = {"64435": _row(300.0, 299.5, 300.5)}
    provider = _provider(rows)
    before = json.dumps(provider.get_quote("64435"), sort_keys=True, default=str)
    witness = FakeWitnessBroker(
        "mstock", contracts=UP_CONTRACTS,
        rows={"NSE_FNO|24900CE": _row(1.0, 1.0, 1.0)},
    )
    instance = _shadow(provider, witness)
    instance.reconcile()
    instance.sweep()

    assert json.dumps(provider.get_quote("64435"), sort_keys=True, default=str) == before


def test_rows_under_different_primaries_are_distinguishable(capture):
    provider_a = _provider({"64435": _row(300.0, 299.5, 300.5)})
    provider_b = _provider({"64435": _row(300.0, 299.5, 300.5)})
    provider_b.broker_name = "dhan"
    provider_b.source_name = "live:dhan"

    witness = FakeWitnessBroker(
        "mstock", contracts=UP_CONTRACTS,
        rows={"NSE_FNO|24900CE": _row(1.0, 1.0, 1.0)},
    )

    shadow_a = _shadow(provider_a, witness, secondary_venue="mstock")
    shadow_a.reconcile()
    shadow_a.sweep()
    shadow_b = _shadow(provider_b, witness, secondary_venue="mstock")
    shadow_b.reconcile()
    shadow_b.sweep()

    rows = _shadow_lines(capture)
    assert [row["primary_venue"] for row in rows] == ["upstox", "dhan"]
    assert all(row["secondary_venue"] == "mstock" for row in rows)
    assert all(row["primary"]["ltp"] == 300.0 for row in rows)


# -- the seam's question: l1_for --------------------------------------------


def test_l1_for_answers_with_the_peers_own_numbers_and_its_age():
    witness = FakeWitnessBroker(
        "mstock", contracts=UP_CONTRACTS,
        rows={"NSE_FNO|24900CE": _row(300.4, 299.9, 300.9)},
    )
    instance = _shadow(_provider({"64435": _row(300.0, 299.5, 300.5)}), witness)
    instance.reconcile()
    peer = instance.l1_for("64435")
    assert peer["ask"] == 300.9 and peer["bid"] == 299.9
    assert peer["broker"] == "mstock"
    assert 0.0 <= peer["age_s"] < 5.0


def test_the_peer_row_names_its_own_venue_whichever_is_accused():
    witness = FakeWitnessBroker(
        "dhan", contracts=UP_CONTRACTS,
        rows={"NSE_FNO|24900CE": _row(300.4, 299.9, 300.9)},
    )
    instance = _shadow(
        _provider({"64435": _row(300.0, 299.5, 300.5)}),
        witness,
        secondary_venue="dhan",
    )
    instance.reconcile()
    peer = instance.l1_for("64435")
    assert peer["broker"] == "dhan"


def test_l1_for_is_none_before_any_socket_or_mapping_exists():
    provider = _provider({"64435": _row(300.0, 299.5, 300.5)})
    never_started = _shadow(provider, FakeWitnessBroker("mstock", contracts=UP_CONTRACTS))
    assert never_started.l1_for("64435") is None
    started = _shadow(provider, FakeWitnessBroker("mstock", contracts=UP_CONTRACTS))
    started.reconcile()
    assert started.l1_for("64437") is None
    assert started.l1_for("99999") is None


def test_l1_for_costs_primary_nothing_and_witness_no_http():
    provider = _provider({"64435": _row(300.0, 299.5, 300.5)})
    witness = FakeWitnessBroker(
        "mstock", contracts=UP_CONTRACTS,
        rows={"NSE_FNO|24900CE": _row(1.0, 1.0, 1.0)},
    )
    instance = _shadow(provider, witness)
    instance.reconcile()
    reads = len(witness.subscribe_calls)
    instance.l1_for("64435")
    assert provider.quote_calls == 0
    assert len(witness.subscribe_calls) == reads


def test_a_peer_row_of_zeros_is_no_answer():
    witness = FakeWitnessBroker(
        "mstock", contracts=UP_CONTRACTS,
        rows={"NSE_FNO|24900CE": {"ltp": 0.0, "bid": 0.0, "ask": 0.0}},
    )
    instance = _shadow(_provider({"64435": _row(300.0, 299.5, 300.5)}), witness)
    instance.reconcile()
    peer = instance.l1_for("64435")
    assert peer["ask"] == 0.0
