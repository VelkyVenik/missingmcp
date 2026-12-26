import dataclasses
import os
import stat
import pytest
from missingmcp.adapters import base
from missingmcp.config import load_config
from missingmcp.adapters.garmin import GarminWorkerForward


def test_login_ok_is_frozen():
    r = base.LoginOk(account_key="me@x.cz", blob='{"t":1}')
    assert r.account_key == "me@x.cz" and r.blob == '{"t":1}'
    with pytest.raises(dataclasses.FrozenInstanceError):
        r.account_key = "other"


def test_login_error_carries_reason():
    e = base.LoginError("try later", reason="blocked")
    assert str(e) == "try later" and e.reason == "blocked"
    assert base.LoginError("x").reason == "unknown"      # default


def test_second_factor_error_carries_state():
    state = ("pending", "me@x.cz")
    e = base.SecondFactorError("wrong code", state=state)
    assert str(e) == "wrong code" and e.state is state


_CFG_ENV = {"GATEWAY_SECRET": "z" * 40, "PUBLIC_URL": "https://x",
            "GARMIN_MCP_CMD": "uvx garmin-mcp"}
CFG = load_config(_CFG_ENV)


def test_garmin_forward_command_comes_from_config():
    assert GarminWorkerForward(CFG).command() == ["uvx", "garmin-mcp"]


FILE_TOOLS = "download_activity_file,download_course_gpx,set_fit_download_dir,upload_course"


def test_garmin_forward_env_is_the_documented_contract(monkeypatch):
    monkeypatch.delenv("GARMIN_DISABLED_TOOLS", raising=False)
    monkeypatch.delenv("GARMIN_ENABLED_TOOLS", raising=False)
    env = GarminWorkerForward(CFG).env(9007, "/data/users/me/tokens")
    assert env == {
        "GARMIN_MCP_TRANSPORT": "streamable-http",
        "GARMIN_MCP_HOST": "127.0.0.1",
        "GARMIN_MCP_PORT": "9007",
        "GARMINTOKENS": "/data/users/me/tokens",
        "GARMIN_MCP_STATELESS_HTTP": "true",
        "GARMIN_DISABLED_TOOLS": FILE_TOOLS,
    }


@pytest.mark.parametrize("allowed, passed_on", [
    ("get_sleep_data, Upload_Course", "get_sleep_data"),
    ("upload_course", ","),   # nothing left: the worker refuses to start
])
def test_garmin_file_tools_stay_off_whatever_the_operator_sets(monkeypatch, allowed, passed_on):
    # The worker ignores its denylist once an allowlist is set.
    monkeypatch.setenv("GARMIN_ENABLED_TOOLS", allowed)
    monkeypatch.setenv("GARMIN_DISABLED_TOOLS", "delete_activity")
    env = GarminWorkerForward(CFG).env(9007, "/w")
    assert env["GARMIN_ENABLED_TOOLS"] == passed_on
    assert env["GARMIN_DISABLED_TOOLS"] == "delete_activity," + FILE_TOOLS


def test_garmin_forward_stateless_rollback_switch():
    cfg = load_config({**_CFG_ENV, "GARMIN_MCP_STATELESS_HTTP": "false"})
    fwd = GarminWorkerForward(cfg)
    assert fwd.stateless is False
    assert fwd.env(9007, "/w")["GARMIN_MCP_STATELESS_HTTP"] == "false"
    assert GarminWorkerForward(CFG).stateless is True


def test_garmin_forward_materialize_writes_0600_tokens_file(tmp_path):
    GarminWorkerForward(CFG).materialize('{"t":1}', str(tmp_path))
    path = tmp_path / "garmin_tokens.json"
    assert path.read_text() == '{"t":1}'
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


from unittest.mock import patch
from missingmcp.adapters import base
from missingmcp.adapters.garmin import GarminAdapter, login


def _adapter():
    return GarminAdapter(CFG)


def test_adapter_attrs():
    a = _adapter()
    assert a.name == "garmin" and a.display_name == "Garmin"
    assert a.authorize_template == "authorize.html"
    assert a.second_factor_template == "mfa.html"
    assert a.forward.command() == ["uvx", "garmin-mcp"]
    assert a.login_hint({"garmin_email": "Me@X.cz"}) == "Me@X.cz"


def test_start_login_ok_normalizes_account_key():
    with patch.object(login, "start_login",
                      return_value=login.LoginResult(status="ok", tokens_json='{"t":1}')):
        r = _adapter().start_login({"garmin_email": " Me@X.cz ", "garmin_password": "pw"})
    assert isinstance(r, base.LoginOk)
    assert r.account_key == "me@x.cz" and r.blob == '{"t":1}'


def test_start_login_mfa_state_carries_email():
    with patch.object(login, "start_login",
                      return_value=login.LoginResult(status="needs_mfa", pending=("P", "S"))):
        r = _adapter().start_login({"garmin_email": "me@x.cz", "garmin_password": "pw"})
    assert isinstance(r, base.SecondFactorNeeded)
    assert r.state == (("P", "S"), "me@x.cz", None)   # + the egress the MFA must reuse


def test_start_login_blocked_maps_message_and_reason():
    with patch.object(login, "start_login",
                      side_effect=login.GarminLoginError("429", reason="blocked")):
        with pytest.raises(base.LoginError) as ei:
            _adapter().start_login({"garmin_email": "me@x.cz", "garmin_password": "pw"})
    assert ei.value.reason == "blocked"
    assert "rate-limiting" in str(ei.value) and "not your password" in str(ei.value)


def test_start_login_auth_error_maps_message():
    with patch.object(login, "start_login",
                      side_effect=login.GarminLoginError("bad", reason="auth")):
        with pytest.raises(base.LoginError) as ei:
            _adapter().start_login({"garmin_email": "me@x.cz", "garmin_password": "pw"})
    assert ei.value.reason == "auth" and "check them" in str(ei.value)


_FORM = {"garmin_email": "me@x.cz", "garmin_password": "pw"}


def test_blocked_login_cools_the_account_down_and_fails_fast():
    # Ticket 12: one "blocked" outcome makes that account's follow-up sign-ins
    # fail fast (same message/reason, zero SSO traffic) until its cooldown
    # expires — Garmin limits repeat sign-ins per account, whatever the IP.
    from missingmcp.adapters.garmin import EgressPool, SsoBreaker, egress
    a = _adapter()
    clock = [1000.0]
    a.pool = EgressPool("", breaker=lambda: SsoBreaker(cooldown=300, clock=lambda: clock[0]),
                        clock=lambda: clock[0])
    calls = []

    def blocked(email, pw, **_kw):
        calls.append(1)
        raise login.GarminLoginError("429", reason="blocked")

    with patch.object(login, "start_login", side_effect=blocked):
        with pytest.raises(base.LoginError):
            a.start_login(_FORM)
        with pytest.raises(base.LoginError) as ei:     # account cooling down: fast, no upstream call
            a.start_login(_FORM)
    assert len(calls) == 1
    assert ei.value.reason == "blocked" and "rate-limiting" in str(ei.value)
    assert a.pool.routes[0].breaker.remaining() == 0   # one account never closes the egress

    clock[0] += egress.ACCOUNT_COOLDOWN_S + 1          # cooldown over: attempts flow again
    with patch.object(login, "start_login",
                      return_value=login.LoginResult(status="ok", tokens_json='{"t":1}')):
        r = a.start_login(_FORM)
    assert r == base.LoginOk(account_key="me@x.cz", blob='{"t":1}')


def test_auth_failures_do_not_trip_the_breaker():
    # Wrong password is the user's problem, not the portal's — every attempt
    # must keep reaching Garmin.
    a = _adapter()
    calls = []

    def bad(email, pw, **_kw):
        calls.append(1)
        raise login.GarminLoginError("bad", reason="auth")

    with patch.object(login, "start_login", side_effect=bad):
        for _ in range(2):
            with pytest.raises(base.LoginError):
                a.start_login(_FORM)
    assert len(calls) == 2


def test_mfa_resume_bypasses_the_breaker():
    # A pending MFA session already passed the portal's first stage; an open
    # breaker must not strand the user holding a valid code.
    a = _adapter()
    for r in a.pool.routes:
        r.breaker.trip()
    with patch.object(login, "resume_login", return_value='{"t":9}'):
        r = a.resume_second_factor((("P", "S"), "Me@X.cz"), {"mfa_code": "123456"})
    assert r == base.LoginOk(account_key="me@x.cz", blob='{"t":9}')


def test_resume_ok_returns_login_ok():
    with patch.object(login, "resume_login", return_value='{"t":9}'):
        r = _adapter().resume_second_factor((("P", "S"), "Me@X.cz"), {"mfa_code": "123456"})
    assert r == base.LoginOk(account_key="me@x.cz", blob='{"t":9}')


def test_resume_failure_is_retryable_with_same_state():
    state = (("P", "S"), "me@x.cz")
    with patch.object(login, "resume_login", side_effect=Exception("wrong code")):
        with pytest.raises(base.SecondFactorError) as ei:
            _adapter().resume_second_factor(state, {"mfa_code": "000000"})
    assert ei.value.state is state
    assert "code didn't work" in str(ei.value) and "password" in str(ei.value)


def test_verify_ok_and_failure():
    with patch.object(login, "verify_tokens", return_value="Vaclav S"):
        assert _adapter().verify('{"t":1}') == "Vaclav S"
    with patch.object(login, "verify_tokens", side_effect=login.GarminLoginError("bad")):
        with pytest.raises(base.LoginError) as ei:
            _adapter().verify('{"t":1}')
    assert "could not be verified" in str(ei.value)


from missingmcp.adapters import build_adapters


def test_registry_builds_all_adapters():
    adapters = build_adapters(CFG)
    assert set(adapters) == {"garmin", "car"}     # car needs no operator secret: always on
    assert adapters["garmin"].name == "garmin"
    assert adapters["car"].name == "car"
    assert adapters["garmin"].forward.command() == ["uvx", "garmin-mcp"]


def test_start_login_password_reset_maps_message():
    with patch.object(login, "start_login",
                      side_effect=login.GarminLoginError("x", reason="password_reset")):
        with pytest.raises(base.LoginError) as ei:
            _adapter().start_login({"garmin_email": "me@x.cz", "garmin_password": "pw"})
    assert ei.value.reason == "password_reset" and "connect.garmin.com" in str(ei.value)
