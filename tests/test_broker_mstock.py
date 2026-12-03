"""Broker auth epic, Task 1.2 — ``MStockBroker`` tests (mocked mStock API).

PRD verification: login → verify_totp → get_session_status returns
``authenticated``. All HTTP is mocked; no test touches the real API.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
import requests

from backtest.brokers import (
    STATUS_AUTHENTICATED,
    STATUS_EXPIRED,
    STATUS_EXPIRING_SOON,
    STATUS_UNAUTHENTICATED,
    MStockBroker,
)

FAKE_TOKEN = "tok-abcdef0123456789"


class _FakeResponse:
    def __init__(self, status_code: int = 200, payload: Any = None):
        self.status_code = status_code
        self._payload = payload

    @property
    def ok(self) -> bool:
        return self.status_code < 400

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


@pytest.fixture()
def broker(monkeypatch) -> MStockBroker:
    monkeypatch.setenv("MSTOCK_API_KEY", "test-api-key")
    monkeypatch.setenv("MSTOCK_BASE_URL", "https://api.mstock.test")
    return MStockBroker()


def _mock_post(monkeypatch, responses: dict[str, Any] | None = None, calls: list | None = None):
    """Patch requests.post with per-endpoint canned responses.

    ``responses`` maps a URL substring (``login``/``verifytotp``) to a
    _FakeResponse or an Exception instance to raise. Every call is appended
    to ``calls`` as (url, data, headers).
    """
    responses = responses or {}

    def fake_post(url, data=None, headers=None, timeout=None):
        if calls is not None:
            calls.append((url, dict(data or {}), dict(headers or {})))
        for fragment, outcome in responses.items():
            if fragment in url:
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome
        return _FakeResponse(200, {"status": "success"})

    monkeypatch.setattr("requests.post", fake_post)


def _login_ok(monkeypatch, calls: list | None = None):
    _mock_post(monkeypatch, {"login": _FakeResponse(200, {"status": "success"})}, calls)


def _verify_ok(monkeypatch, calls: list | None = None):
    _mock_post(
        monkeypatch,
        {"verifytotp": _FakeResponse(200, {"access_token": FAKE_TOKEN})},
        calls,
    )


# ---------------------------------------------------------------------------
# PRD verification: login → verify_totp → authenticated
# ---------------------------------------------------------------------------


def test_prd_verification_flow_login_totp_authenticated(broker, monkeypatch):
    calls: list = []
    _login_ok(monkeypatch, calls)
    _verify_ok(monkeypatch, calls)

    assert broker.login("trader", "s3cret")["success"] is True
    assert broker.verify_totp("123456")["success"] is True

    status = broker.get_session_status()
    assert status["status"] == STATUS_AUTHENTICATED
    assert status["broker"] == "mstock"
    assert status["expires_at"]


# ---------------------------------------------------------------------------
# login()
# ---------------------------------------------------------------------------


def test_login_uses_typea_contract(broker, monkeypatch):
    calls: list = []
    _login_ok(monkeypatch, calls)

    result = broker.login("trader", "s3cret")
    assert result == {
        "success": True,
        "message": "Credentials verified — enter the code from your authenticator app",
        "requires_totp": True,
    }

    url, data, headers = calls[0]
    assert url == "https://api.mstock.test/openapi/typea/connect/login"
    assert data == {"Username": "trader", "Password": "s3cret"}
    assert headers["X-Mirae-Version"] == "1"
    assert headers["Content-Type"] == "application/x-www-form-urlencoded"


def test_login_never_stores_username_or_password(broker, monkeypatch):
    _login_ok(monkeypatch)
    broker.login("secret-user-42", "secret-pass-42")

    dumped = " ".join(repr(v) for v in vars(broker).values())
    assert "secret-user-42" not in dumped
    assert "secret-pass-42" not in dumped


def test_login_rejected_credentials(broker, monkeypatch):
    _mock_post(
        monkeypatch,
        {"login": _FakeResponse(401, {"error": "Invalid credentials"})},
    )
    result = broker.login("trader", "wrong")
    assert result["success"] is False
    assert result["requires_totp"] is False
    assert result["message"] == "Invalid credentials"
    assert broker._temp_auth_context is None


def test_login_error_payload_with_200(broker, monkeypatch):
    _mock_post(monkeypatch, {"login": _FakeResponse(200, {"status": "error"})})
    result = broker.login("trader", "pass")
    assert result["success"] is False
    assert broker._temp_auth_context is None


def test_login_network_error_returns_generic_message(broker, monkeypatch):
    _mock_post(monkeypatch, {"login": requests.ConnectionError("boom [internal dns trace]")})
    result = broker.login("trader", "pass")
    assert result["success"] is False
    assert "reach mStock" in result["message"]
    assert "boom" not in result["message"]  # no internals leaked to the browser


@pytest.mark.parametrize("username,password", [("", "p"), ("u", ""), (None, None)])
def test_login_requires_both_fields(broker, monkeypatch, username, password):
    calls: list = []
    _login_ok(monkeypatch, calls)
    result = broker.login(username, password)
    assert result["success"] is False
    assert calls == []  # never hits the API


def test_login_without_api_key_configured(broker, monkeypatch):
    monkeypatch.delenv("MSTOCK_API_KEY")
    result = broker.login("trader", "pass")
    assert result["success"] is False
    assert "MSTOCK_API_KEY" in result["message"]


# ---------------------------------------------------------------------------
# verify_totp()
# ---------------------------------------------------------------------------


def test_verify_totp_uses_typea_contract(broker, monkeypatch):
    calls: list = []
    _login_ok(monkeypatch, calls)
    _verify_ok(monkeypatch, calls)
    broker.login("trader", "s3cret")
    broker.verify_totp("654321")

    url, data, headers = calls[1]
    assert url == "https://api.mstock.test/openapi/typea/session/verifytotp"
    assert data == {"api_key": "test-api-key", "totp": "654321"}
    assert headers["X-Mirae-Version"] == "1"


def test_verify_totp_reads_nested_access_token(broker, monkeypatch):
    _login_ok(monkeypatch)
    _mock_post(
        monkeypatch,
        {"verifytotp": _FakeResponse(200, {"data": {"access_token": FAKE_TOKEN}})},
    )
    broker.login("trader", "s3cret")
    assert broker.verify_totp("123456")["success"] is True


@pytest.mark.parametrize("bad", ["", "12345", "1234567", "12ab56", "abcdef"])
def test_verify_totp_rejects_bad_format_without_http_call(broker, monkeypatch, bad):
    calls: list = []
    _mock_post(monkeypatch, {}, calls)
    result = broker.verify_totp(bad)
    assert result["success"] is False
    assert result["expires_at"] == ""
    assert calls == []


def test_verify_totp_requires_prior_login(broker, monkeypatch):
    calls: list = []
    _verify_ok(monkeypatch, calls)
    result = broker.verify_totp("123456")
    assert result["success"] is False
    assert "Log in" in result["message"]
    assert calls == []


def test_verify_totp_wrong_code_keeps_temp_context_for_retry(broker, monkeypatch):
    _login_ok(monkeypatch)
    broker.login("trader", "s3cret")

    _mock_post(monkeypatch, {"verifytotp": _FakeResponse(401, {"error": "Invalid TOTP"})})
    result = broker.verify_totp("000000")
    assert result["success"] is False
    assert result["message"] == "Invalid TOTP"
    assert broker._temp_auth_context is not None  # retry allowed

    _verify_ok(monkeypatch)
    assert broker.verify_totp("111111")["success"] is True  # retry succeeds


def test_verify_totp_success_clears_temp_context_and_sets_expiry(broker, monkeypatch):
    _login_ok(monkeypatch)
    broker.login("trader", "s3cret")
    before = datetime.now()

    _verify_ok(monkeypatch)
    result = broker.verify_totp("123456")
    assert result["success"] is True

    assert broker._temp_auth_context is None
    assert broker._session_token == FAKE_TOKEN
    expires_at = datetime.fromisoformat(result["expires_at"])
    # Default TTL is 390 minutes (trading session), give or take test runtime.
    delta_minutes = (expires_at - before).total_seconds() / 60
    assert 385 <= delta_minutes <= 391


def test_verify_totp_prefers_server_provided_lifetime(broker, monkeypatch):
    _login_ok(monkeypatch)
    broker.login("trader", "s3cret")
    before = datetime.now()
    _mock_post(
        monkeypatch,
        {"verifytotp": _FakeResponse(200, {"access_token": FAKE_TOKEN, "expires_in": 600})},
    )
    result = broker.verify_totp("123456")
    delta_minutes = (datetime.fromisoformat(result["expires_at"]) - before).total_seconds() / 60
    assert 9 <= delta_minutes <= 11  # 600 s, not the 390 min default


def test_verify_totp_missing_token_in_response(broker, monkeypatch):
    _login_ok(monkeypatch)
    broker.login("trader", "s3cret")
    _mock_post(monkeypatch, {"verifytotp": _FakeResponse(200, {"status": "success"})})
    result = broker.verify_totp("123456")
    assert result["success"] is False
    assert "session token" in result["message"]


# ---------------------------------------------------------------------------
# get_session_status() lifecycle
# ---------------------------------------------------------------------------


def test_status_unauthenticated_before_any_login(broker):
    assert broker.get_session_status() == {
        "status": STATUS_UNAUTHENTICATED,
        "expires_at": None,
        "broker": "mstock",
    }


def test_status_full_lifecycle_transitions(broker, monkeypatch):
    _login_ok(monkeypatch)
    _verify_ok(monkeypatch)
    broker.login("trader", "s3cret")
    broker.verify_totp("123456")

    now = datetime.now()
    # Freshly authenticated → authenticated (expiry far in the future).
    broker._expires_at = now + timedelta(hours=2)
    assert broker.get_session_status()["status"] == STATUS_AUTHENTICATED

    # 25 minutes left → expiring_soon (inside the 30-minute window).
    broker._expires_at = now + timedelta(minutes=25)
    assert broker.get_session_status()["status"] == STATUS_EXPIRING_SOON

    # Past expiry → expired.
    broker._expires_at = now - timedelta(minutes=1)
    assert broker.get_session_status()["status"] == STATUS_EXPIRED


def test_status_window_boundaries(broker, monkeypatch):
    _login_ok(monkeypatch)
    _verify_ok(monkeypatch)
    broker.login("trader", "s3cret")
    broker.verify_totp("123456")

    now = datetime.now()
    broker._expires_at = now + timedelta(minutes=30)  # exactly at the window edge
    assert broker.get_session_status()["status"] == STATUS_EXPIRING_SOON
    broker._expires_at = now + timedelta(minutes=31)
    assert broker.get_session_status()["status"] == STATUS_AUTHENTICATED
    broker._expires_at = now  # exactly at expiry
    assert broker.get_session_status()["status"] == STATUS_EXPIRED


# ---------------------------------------------------------------------------
# Security: token / credential hygiene
# ---------------------------------------------------------------------------


def test_session_token_never_leaks_into_contract_responses(broker, monkeypatch):
    _login_ok(monkeypatch)
    _verify_ok(monkeypatch)
    broker.login("trader", "s3cret")
    verify = broker.verify_totp("123456")
    status = broker.get_session_status()

    for payload in (verify, status):
        assert FAKE_TOKEN not in json.dumps(payload)
    assert set(status) == {"status", "expires_at", "broker"}
    assert broker.get_session_token() == FAKE_TOKEN  # backend accessor only


def test_get_session_token_none_when_expired(broker, monkeypatch):
    _login_ok(monkeypatch)
    _verify_ok(monkeypatch)
    broker.login("trader", "s3cret")
    broker.verify_totp("123456")
    broker._expires_at = datetime.now() - timedelta(minutes=1)
    assert broker.get_session_token() is None


# ---------------------------------------------------------------------------
# logout()
# ---------------------------------------------------------------------------


def test_logout_clears_all_in_memory_state(broker, monkeypatch):
    _login_ok(monkeypatch)
    _verify_ok(monkeypatch)
    broker.login("trader", "s3cret")
    broker.verify_totp("123456")
    assert broker.get_session_token() == FAKE_TOKEN

    assert broker.logout() is None
    assert broker._session_token is None
    assert broker._expires_at is None
    assert broker._temp_auth_context is None
    assert broker.get_session_status()["status"] == STATUS_UNAUTHENTICATED
    assert broker.get_session_token() is None


def test_restore_session_normalizes_aware_expiry(broker):
    """Remember-session hands back an AWARE expiry (the store re-attaches the
    zone since the 2026-10-01 fix); the broker's session clock is naive-local.
    Mixing them raised TypeError in get_session_status, which failed
    /api/broker/status closed to "Unknown Broker" and blanked the whole
    broker strip after every restart with a remembered mStock session."""
    aware_future = datetime.now().astimezone() + timedelta(hours=2)
    broker.restore_session(FAKE_TOKEN, aware_future)
    assert broker.get_session_status()["status"] == STATUS_AUTHENTICATED
    assert broker.get_session_token() == FAKE_TOKEN

    aware_past = datetime.now(timezone.utc) - timedelta(minutes=1)
    broker.restore_session(FAKE_TOKEN, aware_past)
    assert broker.get_session_status()["status"] == STATUS_EXPIRED
    assert broker.get_session_token() is None

    # ISO strings (as persisted on disk) are accepted too.
    broker.restore_session(FAKE_TOKEN, aware_future.isoformat())
    assert broker.get_session_status()["status"] == STATUS_AUTHENTICATED


# ---------------------------------------------------------------------------
# Transient-gateway 502 retry on the auth POSTs (2026-10-03)
#
# mStock's gateway intermittently 502s under load — the same flakiness already
# worked around for the historical fetcher (ae437e3). The auth path never got
# it, so users had to re-submit the TOTP 2-3 times until a request hit a
# healthy gateway (observed live 11:34). _post now retries 5xx with backoff,
# but a 401 (wrong code/credentials) and a connection error must NOT be
# retried — resending a rejected TOTP wastes its window / risks lockout.
# ---------------------------------------------------------------------------


def _seq_post(monkeypatch, outcomes: list, calls: list | None = None):
    """Patch requests.post to return ``outcomes`` in order (last one repeats)."""
    state = {"n": 0}

    def fake_post(url, data=None, headers=None, timeout=None):
        if calls is not None:
            calls.append(url)
        i = state["n"]
        state["n"] += 1
        outcome = outcomes[i] if i < len(outcomes) else outcomes[-1]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr("requests.post", fake_post)


def _no_sleep(monkeypatch) -> list[float]:
    slept: list[float] = []
    monkeypatch.setattr("backtest.brokers.mstock.time.sleep", lambda s: slept.append(s))
    return slept


def test_verify_totp_retries_transient_502_then_succeeds(broker, monkeypatch):
    _login_ok(monkeypatch)
    broker.login("trader", "s3cret")
    calls: list = []
    slept = _no_sleep(monkeypatch)
    _seq_post(
        monkeypatch,
        [
            _FakeResponse(502, None),
            _FakeResponse(502, None),
            _FakeResponse(200, {"access_token": FAKE_TOKEN}),
        ],
        calls,
    )
    result = broker.verify_totp("123456")
    assert result["success"] is True  # the same code lands after two blips
    assert len(calls) == 3
    assert slept == [0.8, 1.6]  # linear backoff between attempts, none after success


def test_verify_totp_gives_up_after_bounded_502_attempts(broker, monkeypatch):
    import backtest.brokers.mstock as mstock_mod

    _login_ok(monkeypatch)
    broker.login("trader", "s3cret")
    calls: list = []
    _no_sleep(monkeypatch)
    _seq_post(monkeypatch, [_FakeResponse(502, None)], calls)  # repeats forever
    result = broker.verify_totp("123456")
    assert result["success"] is False
    assert "502" in result["message"]
    assert len(calls) == mstock_mod.AUTH_RETRY_ATTEMPTS  # bounded, not infinite


def test_login_retries_transient_502_then_succeeds(broker, monkeypatch):
    calls: list = []
    _no_sleep(monkeypatch)
    _seq_post(
        monkeypatch,
        [_FakeResponse(502, None), _FakeResponse(200, {"status": "success"})],
        calls,
    )
    result = broker.login("trader", "s3cret")
    assert result["success"] is True and result["requires_totp"] is True
    assert len(calls) == 2


def test_wrong_totp_401_is_not_retried(broker, monkeypatch):
    _login_ok(monkeypatch)
    broker.login("trader", "s3cret")
    calls: list = []
    _no_sleep(monkeypatch)
    _seq_post(monkeypatch, [_FakeResponse(401, {"error": "Invalid TOTP"})], calls)
    result = broker.verify_totp("000000")
    assert result["success"] is False
    assert result["message"] == "Invalid TOTP"
    assert len(calls) == 1  # a rejected code is never re-sent


def test_connection_error_propagates_without_retry_or_sleep(broker, monkeypatch):
    calls: list = []
    slept = _no_sleep(monkeypatch)
    _seq_post(monkeypatch, [requests.ConnectionError("reset [dns trace]")], calls)
    result = broker.login("trader", "pass")
    assert result["success"] is False
    assert "reach mStock" in result["message"]
    assert "reset" not in result["message"]  # no internals leaked
    assert len(calls) == 1  # transport error is login's generic path, not retried
    assert slept == []


# ---------------------------------------------------------------------------
# Portfolio / account / market-data — parity with Dhan broker
# ---------------------------------------------------------------------------


def _mock_get(monkeypatch, responses: dict[str, Any] | None = None, calls: list | None = None):
    """Patch requests.get with per-endpoint canned responses.

    ``responses`` maps a URL substring to a _FakeResponse or an Exception.
    Every call is appended to ``calls`` as (url, params, headers).
    """
    responses = responses or {}

    def fake_get(url, params=None, headers=None, timeout=None):
        if calls is not None:
            calls.append((url, params, dict(headers or {})))
        for fragment, outcome in responses.items():
            if fragment in url:
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome
        return _FakeResponse(200, {"status": "success"})

    monkeypatch.setattr("requests.get", fake_get)


def _authed_broker(monkeypatch) -> MStockBroker:
    """Return a broker with an active session (bypasses WebSocket init)."""
    monkeypatch.setenv("MSTOCK_API_KEY", "test-api-key")
    monkeypatch.setenv("MSTOCK_BASE_URL", "https://api.mstock.test")
    br = MStockBroker()
    br._session_token = FAKE_TOKEN
    br._expires_at = datetime.now() + timedelta(hours=6)
    return br


def _authed_post(
    monkeypatch,
    responses: dict[str, Any] | None = None,
    calls: list | None = None,
):
    """Patch requests.post so the authed broker's _request calls hit canned data."""
    _mock_post(monkeypatch, responses, calls)


def test_get_fund_limits(monkeypatch):
    br = _authed_broker(monkeypatch)
    get_calls: list = []
    _mock_get(
        monkeypatch,
        {"fundsummary": _FakeResponse(200, {"availabelBalance": 100000.0})},
        get_calls,
    )
    result = br.get_fund_limits()
    assert result["availabelBalance"] == 100000.0
    assert "fundsummary" in get_calls[0][0]


def test_get_holdings(monkeypatch):
    br = _authed_broker(monkeypatch)
    get_calls: list = []
    _mock_get(
        monkeypatch,
        {"holdings": _FakeResponse(200, {"data": [{"tradingsymbol": "RELIANCE"}]})},
        get_calls,
    )
    result = br.get_holdings()
    assert len(result) == 1
    assert result[0]["tradingsymbol"] == "RELIANCE"
    assert "holdings" in get_calls[0][0]


def test_get_trade_book(monkeypatch):
    br = _authed_broker(monkeypatch)
    get_calls: list = []
    _mock_get(
        monkeypatch,
        {"tradebook": _FakeResponse(200, {"data": [{"tradingsymbol": "NIFTY"}]})},
        get_calls,
    )
    result = br.get_trade_book()
    assert len(result) == 1
    assert result[0]["tradingsymbol"] == "NIFTY"


def test_get_historical_daily_data(monkeypatch):
    br = _authed_broker(monkeypatch)
    get_calls: list = []
    _mock_get(
        monkeypatch,
        {"historical": _FakeResponse(200, {"data": [{"close": 150.0}]})},
        get_calls,
    )
    result = br.get_historical_daily_data(
        segment="nse_cm",
        security_token="2885",
        interval="1d",
        from_date="2026-01-01",
        to_date="2026-12-01",
    )
    assert result["data"][0]["close"] == 150.0
    url, params, _ = get_calls[0]
    assert "nse_cm" in url and "2885" in url and "1d" in url
    assert params == {"from": "2026-01-01", "to": "2026-12-01"}


def test_convert_position(monkeypatch):
    br = _authed_broker(monkeypatch)
    calls: list = []
    _authed_post(
        monkeypatch,
        {"convertposition": _FakeResponse(200, {"status": "ok"})},
        calls,
    )
    result = br.convert_position(
        tradingsymbol="RELIANCE",
        exchange="NSE",
        transaction_type="BUY",
        position_type="LONG",
        quantity=10,
        old_product="INTRADAY",
        new_product="CNC",
    )
    assert result["status"] == "ok"
    url, form_data, _ = calls[0]
    assert "convertposition" in url
    assert form_data["tradingsymbol"] == "RELIANCE"
    assert form_data["old_product"] == "INTRADAY"
    assert form_data["new_product"] == "CNC"


def test_get_trade_history(monkeypatch):
    br = _authed_broker(monkeypatch)
    calls: list = []
    _authed_post(
        monkeypatch,
        {"trades": _FakeResponse(200, {"data": [{"tradingsymbol": "INFY"}]})},
        calls,
    )
    result = br.get_trade_history(from_date="2026-01-01", to_date="2026-12-01")
    assert len(result) == 1
    assert result[0]["tradingsymbol"] == "INFY"
    url, form_data, _ = calls[0]
    assert form_data["fromdate"] == "2026-01-01"
    assert form_data["todate"] == "2026-12-01"


def test_multi_margin_calculator(monkeypatch):
    br = _authed_broker(monkeypatch)
    calls: list = []
    _authed_post(
        monkeypatch,
        {"CalculateBasket": _FakeResponse(200, {"total_margin": 50000.0})},
        calls,
    )
    result = br.multi_margin_calculator(
        scrip_list=[
            {
                "scriptcode": 2885,
                "exch_id": "NSE",
                "buy_sell_indi": "BUY",
                "ord_qty": 10,
                "ord_type": "MARKET",
                "ord_product": "INTRADAY",
            }
        ],
        include_position=False,
    )
    assert result["total_margin"] == 50000.0
    url, form_data, _ = calls[0]
    assert "CalculateBasket" in url
    assert form_data["include_exist_pos"] == "false"


def test_cancel_all_orders(monkeypatch):
    br = _authed_broker(monkeypatch)
    calls: list = []
    _authed_post(
        monkeypatch,
        {"cancelall": _FakeResponse(200, {"status": "ok"})},
        calls,
    )
    result = br.cancel_all_orders()
    assert result["status"] == "ok"
    assert "cancelall" in calls[0][0]


def test_get_ohlc(monkeypatch):
    br = _authed_broker(monkeypatch)
    get_calls: list = []
    _mock_get(
        monkeypatch,
        {"ohlc": _FakeResponse(200, {"data": [{"close": 2800.0}]})},
        get_calls,
    )
    result = br.get_ohlc(["NSE:RELIANCE", "NFO:NIFTY"])
    assert result["data"][0]["close"] == 2800.0
    url, params, _ = get_calls[0]
    assert params == [("i", "NSE:RELIANCE"), ("i", "NFO:NIFTY")]


def test_new_methods_require_session(monkeypatch):
    """Every new method fails cleanly without a session — no HTTP call."""
    monkeypatch.setenv("MSTOCK_API_KEY", "test-api-key")
    monkeypatch.setenv("MSTOCK_BASE_URL", "https://api.mstock.test")
    br = MStockBroker()
    from backtest.brokers.mstock import MStockOrderError

    methods_that_need_session = [
        lambda: br.get_fund_limits(),
        lambda: br.get_holdings(),
        lambda: br.get_trade_book(),
        lambda: br.get_historical_daily_data("nse_cm", "2885", "1d", "2026-01-01", "2026-12-01"),
        lambda: br.convert_position("RELIANCE", "NSE", "BUY", "LONG", 10, "MIS", "CNC"),
        lambda: br.get_trade_history("2026-01-01", "2026-12-01"),
        lambda: br.multi_margin_calculator([]),
        lambda: br.cancel_all_orders(),
        lambda: br.get_ohlc(["NSE:RELIANCE"]),
    ]
    for fn in methods_that_need_session:
        with pytest.raises(MStockOrderError, match="no active mStock session"):
            fn()


def test_extract_data_rows_handles_envelope_and_list():
    """_extract_data_rows pulls rows from both envelope and bare list."""
    from backtest.brokers.mstock import MStockBroker

    assert MStockBroker._extract_data_rows({"data": [{"a": 1}]}) == [{"a": 1}]
    assert MStockBroker._extract_data_rows([{"b": 2}]) == [{"b": 2}]
    assert MStockBroker._extract_data_rows({"no_data": True}) == []
    assert MStockBroker._extract_data_rows(None) == []
