import json
import os
import pytest
from unittest.mock import patch, MagicMock
from missingmcp.adapters.garmin import login as garmin_login


def _fake_garmin_factory(needs_mfa=False, dump_payload='{"oauth":"tok"}'):
    """Return a fake Garmin class whose .dump writes garmin_tokens.json."""
    def dump(path):
        with open(os.path.join(path, "garmin_tokens.json"), "w") as f:
            f.write(dump_payload)

    def make(*args, **kwargs):
        g = MagicMock()
        g.client.dump.side_effect = dump
        if needs_mfa and (kwargs.get("password") or len(args) >= 2):
            g.login.return_value = ("needs_mfa", "STATE")
        else:
            g.login.return_value = (None, None)
        g.get_full_name.return_value = "Vaclav S"
        return g
    return make


def test_login_no_mfa_returns_tokens():
    with patch.object(garmin_login, "Garmin", side_effect=_fake_garmin_factory()):
        r = garmin_login.start_login("me@x.cz", "pw")
    assert r.status == "ok"
    assert json.loads(r.tokens_json) == {"oauth": "tok"}


def test_login_needs_mfa_then_resume():
    with patch.object(garmin_login, "Garmin", side_effect=_fake_garmin_factory(needs_mfa=True)):
        r = garmin_login.start_login("me@x.cz", "pw")
        assert r.status == "needs_mfa"
        assert r.tokens_json is None
        tokens = garmin_login.resume_login(r.pending, "123456")
    assert json.loads(tokens) == {"oauth": "tok"}


def test_login_does_not_retry_blocked():
    # Ticket 12: a second round after "blocked" only doubles our SSO footprint
    # on an egress Cloudflare is scoring; the adapter's cooldowns decide next.
    calls = {"n": 0}

    def make(*a, **k):
        g = MagicMock()

        def login(*la, **lk):
            calls["n"] += 1
            raise garmin_login.GarminConnectConnectionError("Portal login failed: HTTP 403")

        g.login.side_effect = login
        return g

    with patch.object(garmin_login, "Garmin", side_effect=make):
        with pytest.raises(garmin_login.GarminLoginError) as ei:
            garmin_login.start_login("me@x.cz", "pw", attempts=2, backoff=0, sleep=lambda s: None)
    assert ei.value.reason == "blocked" and calls["n"] == 1


def test_login_retries_unexpected_failure_once():
    calls = {"n": 0}

    def dump(path):
        with open(os.path.join(path, "garmin_tokens.json"), "w") as f:
            f.write('{"oauth":"tok"}')

    def make(*a, **k):
        g = MagicMock()
        g.client.dump.side_effect = dump

        def login(*la, **lk):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ValueError("flaky parse")
            return (None, None)

        g.login.side_effect = login
        return g

    with patch.object(garmin_login, "Garmin", side_effect=make):
        r = garmin_login.start_login("me@x.cz", "pw", attempts=2, backoff=0, sleep=lambda s: None)
    assert r.status == "ok" and calls["n"] == 2


def test_login_auth_error_not_retried():
    calls = {"n": 0}

    def make(*a, **k):
        g = MagicMock()

        def login(*la, **lk):
            calls["n"] += 1
            raise garmin_login.GarminConnectAuthenticationError("401 Unauthorized")

        g.login.side_effect = login
        return g

    with patch.object(garmin_login, "Garmin", side_effect=make):
        with pytest.raises(garmin_login.GarminLoginError) as ei:
            garmin_login.start_login("me@x.cz", "wrong", attempts=3, sleep=lambda s: None)
    assert ei.value.reason == "auth" and calls["n"] == 1   # wrong password: never retried


def test_login_blocked_exhausted_raises_blocked():
    def make(*a, **k):
        g = MagicMock()
        g.login.side_effect = garmin_login.GarminConnectTooManyRequestsError("429 rate limited")
        return g

    with patch.object(garmin_login, "Garmin", side_effect=make):
        with pytest.raises(garmin_login.GarminLoginError) as ei:
            garmin_login.start_login("me@x.cz", "pw", attempts=2, backoff=0, sleep=lambda s: None)
    assert ei.value.reason == "blocked"


def test_verify_tokens_returns_name():
    with patch.object(garmin_login, "Garmin", side_effect=_fake_garmin_factory()):
        name = garmin_login.verify_tokens('{"oauth":"tok"}')
    assert name == "Vaclav S"


def test_verify_tokens_succeeds_when_name_empty():
    # A valid, authenticated account can legitimately have an empty fullName
    # (garminconnect defaults fullName to ""). Successful login (no exception)
    # already proves authentication, so an empty name must NOT be rejected.
    def make(*a, **k):
        g = MagicMock()
        g.login.return_value = (None, None)
        g.get_full_name.return_value = ""
        return g
    with patch.object(garmin_login, "Garmin", side_effect=make):
        name = garmin_login.verify_tokens('{"oauth":"tok"}')
    assert name == ""


def test_verify_tokens_raises_when_login_fails():
    # A genuine auth failure (login raises) must still surface as GarminLoginError.
    def make(*a, **k):
        g = MagicMock()
        g.login.side_effect = garmin_login.GarminConnectAuthenticationError("401 Unauthorized")
        return g
    with patch.object(garmin_login, "Garmin", side_effect=make):
        with pytest.raises(garmin_login.GarminLoginError):
            garmin_login.verify_tokens('{"oauth":"tok"}')


def test_installed_garminconnect_honors_skip_strategies():
    """The real library, not a mock: login.start_login sets
    client.skip_strategies, which garminconnect < 0.3.17 silently ignores (it
    has no such attribute). Production ran 0.3.2 for weeks because the worker's
    pin overwrote the gateway's in a shared site-packages — every proxied
    sign-in then burned the mobile strategies' 429s on our egress."""
    import inspect
    from garminconnect import Garmin
    from garminconnect import client as gc_client

    g = Garmin(email="me@x.cz", password="pw", return_on_mfa=True)
    assert g.client.skip_strategies == set()
    assert "skip_strategies" in inspect.getsource(gc_client.Client.login)


def _exhausted(title):
    def make(*a, **k):
        g = MagicMock()
        g.login.side_effect = garmin_login.GarminConnectConnectionError(
            f"All login strategies exhausted: Widget login: unexpected title '{title}'")
        return g
    return make


def test_sign_in_page_coming_back_is_wrong_credentials_not_blocked():
    # 38 of 40 "blocked" sign-ins (2026-10-11/12) were this: Garmin re-rendered
    # the sign-in form, no 429 anywhere.
    with patch.object(garmin_login, "Garmin",
                      side_effect=_exhausted("GARMIN Authentication Application")):
        with pytest.raises(garmin_login.GarminLoginError) as ei:
            garmin_login.start_login("me@x.cz", "wrong", sleep=lambda s: None)
    assert ei.value.reason == "auth"
    assert ei.value.page == "GARMIN Authentication Application"


@pytest.mark.parametrize("status", [429, 503])
def test_garmin_token_outage_after_a_good_password_is_not_blocked(monkeypatch, status):
    # The real library from the token exchange up, so a reworded or rewrapped
    # error shows up here.
    from garminconnect import client as gc_client

    monkeypatch.setattr(gc_client.Client, "_di_token_post", lambda *a, **k: MagicMock(
        status_code=status, ok=False))

    def login(self, *a, **k):
        self.cs = MagicMock()
        self.cs.get.side_effect = OSError("down")
        self._establish_session("ticket")
    monkeypatch.setattr(gc_client.Client, "login", login)
    with pytest.raises(garmin_login.GarminLoginError) as ei:
        garmin_login.start_login("me@x.cz", "pw", sleep=lambda s: None)
    assert ei.value.reason == "unknown"


def test_set_password_page_is_password_reset():
    with patch.object(garmin_login, "Garmin", side_effect=_exhausted("Set Password")):
        with pytest.raises(garmin_login.GarminLoginError) as ei:
            garmin_login.start_login("me@x.cz", "pw", sleep=lambda s: None)
    assert ei.value.reason == "password_reset" and ei.value.page == "Set Password"


def test_unknown_page_stays_blocked_with_its_title():
    with patch.object(garmin_login, "Garmin", side_effect=_exhausted("Just a moment...")):
        with pytest.raises(garmin_login.GarminLoginError) as ei:
            garmin_login.start_login("me@x.cz", "pw", sleep=lambda s: None)
    assert ei.value.reason == "blocked" and ei.value.page == "Just a moment..."


def _exhausted_with(text):
    def make(*a, **k):
        g = MagicMock()
        g.login.side_effect = garmin_login.GarminConnectConnectionError(
            f"Login failed: All login strategies exhausted: {text}")
        return g
    return make


@pytest.mark.parametrize("text", [
    # prod 2026-10-17: squid without its floating IP answered CONNECT with 503
    "ConnectionError: Failed to perform, curl: (7) CONNECT tunnel failed, response 503.",
    "ProxyError: Failed to perform, curl: (56) CONNECT tunnel failed, response 407.",
    "ConnectionError: Failed to perform, curl: (7) Failed to connect to 10.0.0.1 port 3129",
    "ProxyError: Failed to perform, curl: (97) proxy handshake error",
])
def test_a_proxy_that_cannot_carry_the_sign_in_is_egress_not_blocked(text):
    with patch.object(garmin_login, "Garmin", side_effect=_exhausted_with(text)):
        with pytest.raises(garmin_login.GarminLoginError) as ei:
            garmin_login.start_login("me@x.cz", "pw", sleep=lambda s: None)
    assert ei.value.reason == "egress"


def test_garmin_answering_429_through_the_proxy_stays_blocked():
    text = "GarminConnectTooManyRequestsError: Widget embed GET returned 429"
    with patch.object(garmin_login, "Garmin", side_effect=_exhausted_with(text)):
        with pytest.raises(garmin_login.GarminLoginError) as ei:
            garmin_login.start_login("me@x.cz", "pw", sleep=lambda s: None)
    assert ei.value.reason == "blocked"
