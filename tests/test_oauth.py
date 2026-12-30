import html
import re
import hashlib
import base64
import pytest
from unittest.mock import patch
from urllib.parse import urlparse, parse_qs
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient
from missingmcp import store, oauth, security
from missingmcp.adapters.garmin import GarminAdapter, login as garmin_login
from missingmcp.config import load_config

CONFIG = load_config({"GATEWAY_SECRET": "z" * 40, "PUBLIC_URL": "https://gw.example.com"})
ADAPTER = GarminAdapter(CONFIG)


@pytest.fixture(autouse=True)
def _fresh_sso_breaker():
    # ADAPTER is shared across this module's tests, and one "blocked" sign-in
    # legitimately opens its SSO breaker for every later attempt — exactly the
    # cross-request behavior production wants, and exactly the cross-TEST state
    # leak a suite must not have.
    from missingmcp.adapters.garmin import EgressPool
    ADAPTER.pool = EgressPool(CONFIG.garmin_sso_proxy)
    yield


@pytest.fixture
def conn():
    c = store.init_db(":memory:")
    yield c
    c.close()


def test_metadata_shape():
    m = oauth.metadata(CONFIG, ADAPTER)
    assert m["issuer"] == "https://gw.example.com/garmin"
    assert m["authorization_endpoint"] == "https://gw.example.com/garmin/oauth/authorize"
    assert m["token_endpoint"] == "https://gw.example.com/garmin/oauth/token"
    assert m["registration_endpoint"] == "https://gw.example.com/garmin/oauth/register"
    assert m["code_challenge_methods_supported"] == ["S256"]


def test_protected_resource_metadata_shape():
    m = oauth.protected_resource_metadata(CONFIG, ADAPTER)
    assert m["resource"] == "https://gw.example.com/garmin/mcp"
    assert m["authorization_servers"] == ["https://gw.example.com/garmin"]


def _client_app(conn):
    async def reg(request):
        return await oauth.register_client(request, conn, CONFIG, ADAPTER)
    return TestClient(Starlette(routes=[Route("/oauth/register", reg, methods=["POST"])]))


def test_register_returns_client_id(conn):
    c = _client_app(conn)
    resp = c.post("/oauth/register", json={"redirect_uris": ["https://claude.ai/cb"]})
    assert resp.status_code == 201
    body = resp.json()
    assert body["client_id"]
    assert body["client_secret"]
    # RFC 7591: REQUIRED (as a number) whenever a client_secret is issued;
    # strict clients (oauth4webapi, e.g. Smithery) reject the response without it.
    assert body["client_secret_expires_at"] == 0
    assert isinstance(body["client_id_issued_at"], int)
    assert body["redirect_uris"] == ["https://claude.ai/cb"]
    stored = store.get_client(conn, body["client_id"])
    assert stored is not None
    assert stored["client_secret_hash"] == store.hash_token(body["client_secret"])


def test_register_rejects_missing_redirect_uris(conn):
    c = _client_app(conn)
    resp = c.post("/oauth/register", json={})
    assert resp.status_code == 400


def test_register_rejects_empty_redirect_uris(conn):
    c = _client_app(conn)
    assert c.post("/oauth/register", json={"redirect_uris": []}).status_code == 400


def test_register_rejects_empty_string_redirect_uri(conn):
    c = _client_app(conn)
    assert c.post("/oauth/register", json={"redirect_uris": [""]}).status_code == 400


def _authz_app(conn, cfg=CONFIG):
    state = oauth.AuthState(security.CsrfStore())
    async def aget(request):
        return await oauth.authorize_get(request, ADAPTER, state, conn, cfg)
    async def apost(request):
        return await oauth.authorize_post(request, ADAPTER, state, conn, cfg)
    app = Starlette(routes=[
        Route("/oauth/authorize", aget, methods=["GET"]),
        Route("/oauth/authorize", apost, methods=["POST"]),
    ])
    return TestClient(app, follow_redirects=False), state


def _register(conn):
    cid = security.new_secret(8)
    store.create_client(conn, cid, "h", ["https://claude.ai/cb"], "Claude", "garmin")
    return cid


def test_authorize_get_renders_form(conn):
    client, _ = _authz_app(conn)
    cid = _register(conn)
    r = client.get("/oauth/authorize", params={
        "client_id": cid, "redirect_uri": "https://claude.ai/cb",
        "state": "xyz", "code_challenge": "abc", "code_challenge_method": "S256",
        "response_type": "code",
    })
    assert r.status_code == 200
    assert "garmin_email" in r.text
    assert "csrf" in r.text
    assert 'action="/garmin/oauth/authorize"' in r.text
    assert "Claude, ChatGPT or Grok" in r.text and "Anthropic" not in r.text   # any client signs in here


def test_authorize_get_rejects_bad_redirect(conn):
    client, _ = _authz_app(conn)
    cid = _register(conn)
    r = client.get("/oauth/authorize", params={
        "client_id": cid, "redirect_uri": "https://evil.com/cb",
        "state": "xyz", "code_challenge": "abc", "code_challenge_method": "S256",
    })
    assert r.status_code == 400


def test_login_no_mfa_redirects_with_code(conn):
    client, state = _authz_app(conn)
    cid = _register(conn)
    # obtain a CSRF token the way the GET would mint one
    csrf = state.csrf.issue()
    with patch.object(garmin_login, "start_login",
                      return_value=garmin_login.LoginResult(status="ok", tokens_json='{"t":1}')), \
         patch.object(garmin_login, "verify_tokens", return_value="Vaclav S"), \
         patch.object(oauth, "log") as log_spy:
        r = client.post("/oauth/authorize", data={
            "csrf": csrf, "client_id": cid, "redirect_uri": "https://claude.ai/cb",
            "state": "xyz", "code_challenge": "abc", "code_challenge_method": "S256",
            "garmin_email": "Me@X.cz", "garmin_password": "pw",
        })
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["state"] == ["xyz"]
    assert q["code"]
    # account stored under normalized (lowercased) email
    assert store.get_account_tokens(conn, "garmin", "me@x.cz", CONFIG.gateway_secret) == '{"t":1}'
    # operators query this exact literal in the logs — a typo here breaks monitoring silently
    status_calls = [c.kwargs["status"] for c in log_spy.call_args_list if c.args and c.args[0] == "login-start-result"]
    assert status_calls == ["ok"]


def test_login_mfa_then_verify_redirects(conn):
    client, state = _authz_app(conn)
    cid = _register(conn)
    csrf1 = state.csrf.issue()
    with patch.object(garmin_login, "start_login",
                      return_value=garmin_login.LoginResult(status="needs_mfa", pending=("P", "S"))), \
         patch.object(oauth, "log") as log_spy:
        r1 = client.post("/oauth/authorize", data={
            "csrf": csrf1, "client_id": cid, "redirect_uri": "https://claude.ai/cb",
            "state": "xyz", "code_challenge": "abc", "code_challenge_method": "S256",
            "garmin_email": "me@x.cz", "garmin_password": "pw",
        })
    assert r1.status_code == 200 and "login_id" in r1.text
    assert "No code after a minute?" in r1.text
    _assert_signin_link(r1.text, {"client_id": cid, "redirect_uri": "https://claude.ai/cb",
                                  "state": "xyz", "code_challenge": "abc",
                                  "code_challenge_method": "S256"})
    # operators query this exact literal in the logs — a typo here breaks monitoring silently
    status_calls = [c.kwargs["status"] for c in log_spy.call_args_list if c.args and c.args[0] == "login-start-result"]
    assert status_calls == ["needs_mfa"]
    assert "{OPERATOR_NAME}" not in r1.text  # operator placeholder must be filled on the normal MFA page
    # extract login_id and a fresh csrf rendered into the MFA page
    login_id = re.search(r'name="login_id" value="([^"]+)"', r1.text).group(1)
    csrf2 = re.search(r'name="csrf" value="([^"]+)"', r1.text).group(1)
    with patch.object(garmin_login, "resume_login", return_value='{"t":9}'), \
         patch.object(garmin_login, "verify_tokens", return_value="Vaclav S"):
        r2 = client.post("/oauth/authorize", data={
            "csrf": csrf2, "login_id": login_id, "mfa_code": "123456",
        })
    assert r2.status_code == 302
    assert store.get_account_tokens(conn, "garmin", "me@x.cz", CONFIG.gateway_secret) == '{"t":9}'


def _signin_form(state, cid, **extra):
    return {"csrf": state.csrf.issue(), "client_id": cid, "redirect_uri": "https://claude.ai/cb",
            "state": "xyz", "code_challenge": "abc", "code_challenge_method": "S256",
            "garmin_email": "me@x.cz", "garmin_password": "pw", **extra}


def test_signin_form_offers_mails_with_a_ticked_box(conn):
    client, _ = _authz_app(conn)
    page = client.get("/oauth/authorize", params={
        "client_id": _register(conn), "redirect_uri": "https://claude.ai/cb",
        "state": "xyz", "code_challenge": "abc", "code_challenge_method": "S256"}).text
    assert "few times a year" in page and 'href="/privacy"' in page
    assert '<input type="checkbox" name="mail_ok" value="1" checked>' in page


@pytest.mark.parametrize("choice, opted_out", [
    ({"mail_choice": "1", "mail_ok": "1"}, False), ({"mail_choice": "1"}, True),
    ({}, False)])                      # a form opened before the choice existed
def test_unticking_the_box_opts_out(conn, choice, opted_out):
    client, state = _authz_app(conn)
    form = _signin_form(state, _register(conn), **choice)
    with patch.object(garmin_login, "start_login",
                      return_value=garmin_login.LoginResult(status="ok", tokens_json="{}")), \
         patch.object(garmin_login, "verify_tokens", return_value="V"):
        assert client.post("/oauth/authorize", data=form).status_code == 302
    assert store.is_unsubscribed(conn, "me@x.cz") is opted_out
    assert store.campaign_audience(conn, "all") == ([] if opted_out else ["me@x.cz"])


def test_signing_in_again_with_the_box_ticked_keeps_the_opt_out(conn):
    client, state = _authz_app(conn)
    store.add_unsubscribe(conn, "me@x.cz", "link")
    with patch.object(garmin_login, "start_login",
                      return_value=garmin_login.LoginResult(status="ok", tokens_json="{}")), \
         patch.object(garmin_login, "verify_tokens", return_value="V"):
        client.post("/oauth/authorize", data=_signin_form(
            state, _register(conn), mail_choice="1", mail_ok="1"))
    assert store.is_unsubscribed(conn, "me@x.cz")


def test_opt_out_survives_a_failed_signin_and_mfa(conn):
    client, state = _authz_app(conn)
    cid = _register(conn)
    with patch.object(garmin_login, "start_login", side_effect=garmin_login.GarminLoginError("no", reason="credentials")):
        page = client.post("/oauth/authorize", data=_signin_form(state, cid, mail_choice="1")).text
    assert 'name="mail_ok" value="1">' in page               # still unticked
    assert not store.is_unsubscribed(conn, "me@x.cz")        # nothing before a verified sign-in
    with patch.object(garmin_login, "start_login",
                      return_value=garmin_login.LoginResult(status="needs_mfa", pending=("P", "S"))):
        mfa = client.post("/oauth/authorize", data=_signin_form(state, cid, mail_choice="1")).text
    with patch.object(garmin_login, "resume_login", return_value="{}"), \
         patch.object(garmin_login, "verify_tokens", return_value="V"):
        client.post("/oauth/authorize", data={
            "csrf": re.search(r'name="csrf" value="([^"]+)"', mfa).group(1),
            "login_id": re.search(r'name="login_id" value="([^"]+)"', mfa).group(1),
            "mfa_code": "123456"})
    assert store.is_unsubscribed(conn, "me@x.cz")


def test_authorize_get_unknown_client_explains_recovery(conn, capsys):
    # Claude/ChatGPT cache their DCR registration — when it's gone (orphan
    # sweep), the user is stuck until they re-add the connector. Tell them.
    # The client_id must have the shape we issue (token_urlsafe(16)), otherwise
    # this is the other failure below.
    client, _ = _authz_app(conn)
    r = client.get("/oauth/authorize?response_type=code&client_id=fIywIaqb21PY3SlEPDyg9A"
                   "&redirect_uri=https://claude.ai/cb&code_challenge=abc"
                   "&code_challenge_method=S256&state=x")
    assert r.status_code == 400
    assert "registration expired" in r.text.lower()
    assert "remove the connector" in r.text.lower()
    assert "add it again" in r.text.lower()
    assert "authorize-unknown-client" in capsys.readouterr().out


def test_authorize_get_user_supplied_client_id_says_leave_oauth_fields_empty(conn, capsys):
    # Observed in production on 6 accounts in one week: the connector is added
    # with the client's optional "OAuth Client ID" field filled in — usually the
    # user's own email — so the client skips DCR and sends that. "Re-add the
    # connector" is useless advice here; they re-add it and fill the field again.
    # A value carrying @ or . cannot be one we issued, so say what to do instead.
    client, _ = _authz_app(conn)
    r = client.get("/oauth/authorize?response_type=code&client_id=ilya@example.com"
                   "&redirect_uri=https://claude.ai/cb&code_challenge=abc"
                   "&code_challenge_method=S256&state=x")
    assert r.status_code == 400
    body = r.text.lower()
    assert "leave the oauth fields empty" in body
    assert "only the url" in body
    assert "registration expired" not in body        # the misleading advice is gone
    out = capsys.readouterr().out
    assert "authorize-client-id-not-dcr" in out      # counted apart from stale DCR
    assert "ilya@example.com" not in r.text          # never reflect it into the page


def test_authorize_post_bad_csrf_rerenders_form(conn):
    # An expired/forged one-time token must NOT dead-end the sign-in (prod logs
    # showed 41% of login POSTs dying here): re-render the form with a fresh
    # token and the OAuth params preserved, so the user just tries again.
    client, _ = _authz_app(conn)
    cid = _register(conn)
    r = client.post("/oauth/authorize", data={
        "csrf": "forged", "client_id": cid, "redirect_uri": "https://claude.ai/cb",
        "state": "xyz", "code_challenge": "abc", "code_challenge_method": "S256",
        "garmin_email": "me@x.cz", "garmin_password": "pw",
    })
    assert r.status_code == 200
    assert "session expired" in r.text.lower()               # inline error, not a 400 page
    assert f'name="client_id" value="{cid}"' in r.text       # OAuth params preserved
    assert 'name="csrf" value="forged"' not in r.text        # fresh token issued
    assert 'name="csrf" value="' in r.text


def test_authorize_get_rejects_non_s256(conn):
    client, _ = _authz_app(conn)
    cid = _register(conn)
    r = client.get("/oauth/authorize", params={
        "client_id": cid, "redirect_uri": "https://claude.ai/cb",
        "state": "xyz", "code_challenge": "abc", "code_challenge_method": "plain",
    })
    assert r.status_code == 400


def test_authorize_get_escapes_reflected_state(conn):
    client, _ = _authz_app(conn)
    cid = _register(conn)
    r = client.get("/oauth/authorize", params={
        "client_id": cid, "redirect_uri": "https://claude.ai/cb",
        "state": '"><script>alert(1)</script>', "code_challenge": "abc",
        "code_challenge_method": "S256",
    })
    assert r.status_code == 200
    assert "<script>" not in r.text  # reflected state must be escaped


def test_authorize_post_mfa_rejects_tampered_redirect(conn):
    client, state = _authz_app(conn)
    cid = _register(conn)
    params = {"client_id": cid, "redirect_uri": "https://evil.com/cb", "state": "s",
              "code_challenge": "abc", "code_challenge_method": "S256"}
    lid = state.put_mfa((("P", "S"), "me@x.cz"), params, "garmin")
    csrf = state.csrf.issue()
    r = client.post("/oauth/authorize", data={"csrf": csrf, "login_id": lid, "mfa_code": "123456"})
    assert r.status_code == 400


def _token_app(conn):
    async def tok(request):
        return await oauth.token_exchange(request, conn, CONFIG)
    return TestClient(Starlette(routes=[Route("/oauth/token", tok, methods=["POST"])]))


def _pkce_pair():
    verifier = "verifier-abcdef-1234567890"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def test_token_exchange_happy_path(conn):
    cid = security.new_secret(8)
    csecret = "topsecret"
    store.create_client(conn, cid, store.hash_token(csecret), ["https://claude.ai/cb"], "Claude", "garmin")
    store.upsert_account(conn, "garmin", "me@x.cz", "{}", CONFIG.gateway_secret)
    verifier, challenge = _pkce_pair()
    code = "thecode"
    store.create_code(conn, store.hash_token(code), cid, "https://claude.ai/cb", challenge, "S256", "garmin", "me@x.cz")
    c = _token_app(conn)
    r = c.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": "https://claude.ai/cb",
        "client_id": cid, "client_secret": csecret, "code_verifier": verifier,
    })
    assert r.status_code == 200
    token = r.json()["access_token"]
    assert store.account_key_for_token_hash(conn, store.hash_token(token)) == ("garmin", "me@x.cz")


def test_login_blocked_shows_retry_message(conn):
    client, state = _authz_app(conn)
    cid = _register(conn)
    csrf = state.csrf.issue()
    with patch.object(garmin_login, "start_login",
                      side_effect=garmin_login.GarminLoginError("429 rate limited", reason="blocked")):
        r = client.post("/oauth/authorize", data={
            "csrf": csrf, "client_id": cid, "redirect_uri": "https://claude.ai/cb",
            "state": "xyz", "code_challenge": "abc", "code_challenge_method": "S256",
            "garmin_email": "me@x.cz", "garmin_password": "pw",
        })
    assert r.status_code == 200
    assert "rate-limiting" in r.text                         # Garmin-side limit, not "wrong password"
    assert "not your password" in r.text
    assert "garmin_email" in r.text                          # form re-rendered to retry


def test_blocked_login_opens_breaker_for_the_next_form_post(conn):
    # Ticket 12 end-to-end: after one blocked sign-in, the next authorize POST
    # fails fast with the same "rate-limiting" copy — no second Garmin call.
    client, state = _authz_app(conn)
    cid = _register(conn)
    calls = []

    def blocked(email, pw, **_kw):
        calls.append(1)
        raise garmin_login.GarminLoginError("429 rate limited", reason="blocked")

    with patch.object(garmin_login, "start_login", side_effect=blocked):
        for _ in range(2):
            r = client.post("/oauth/authorize", data={
                "csrf": state.csrf.issue(), "client_id": cid,
                "redirect_uri": "https://claude.ai/cb", "state": "xyz",
                "code_challenge": "abc", "code_challenge_method": "S256",
                "garmin_email": "me@x.cz", "garmin_password": "pw",
            })
            assert r.status_code == 200
            assert "rate-limiting" in r.text
    assert len(calls) == 1                                   # second POST never reached Garmin


def test_login_timeout_shows_retry_message(conn):
    # A synchronous Garmin sign-in that Garmin is rate-limiting can block for
    # minutes (observed: a 125s authorize POST). The handler must cap it and
    # re-render the form instead of hanging (and instead of freezing the loop).
    import time as _time
    import dataclasses
    cfg = dataclasses.replace(CONFIG, login_timeout=0.05)
    client, state = _authz_app(conn, cfg)
    cid = _register(conn)
    csrf = state.csrf.issue()

    def _slow(*a, **k):
        _time.sleep(0.4)  # far longer than the 0.05s deadline
        return garmin_login.LoginResult(status="ok", tokens_json='{"t":1}')

    with patch.object(garmin_login, "start_login", side_effect=_slow):
        r = client.post("/oauth/authorize", data={
            "csrf": csrf, "client_id": cid, "redirect_uri": "https://claude.ai/cb",
            "state": "xyz", "code_challenge": "abc", "code_challenge_method": "S256",
            "garmin_email": "me@x.cz", "garmin_password": "pw",
        })
    assert r.status_code == 200
    assert "timed out" in r.text.lower()                 # honest timeout message
    assert "garmin_email" in r.text                      # form re-rendered to retry
    assert store.get_account_tokens(conn, "garmin", "me@x.cz", CONFIG.gateway_secret) is None


def test_login_verify_failure_rerenders_form(conn):
    client, state = _authz_app(conn)
    cid = _register(conn)
    csrf = state.csrf.issue()
    with patch.object(garmin_login, "start_login",
                      return_value=garmin_login.LoginResult(status="ok", tokens_json='{"t":1}')), \
         patch.object(garmin_login, "verify_tokens",
                      side_effect=garmin_login.GarminLoginError("bad")):
        r = client.post("/oauth/authorize", data={
            "csrf": csrf, "client_id": cid, "redirect_uri": "https://claude.ai/cb",
            "state": "xyz", "code_challenge": "abc", "code_challenge_method": "S256",
            "garmin_email": "me@x.cz", "garmin_password": "pw",
        })
    assert r.status_code == 200
    assert "garmin_email" in r.text                      # re-rendered login form
    assert store.get_account_tokens(conn, "garmin", "me@x.cz", CONFIG.gateway_secret) is None  # not stored


def test_mfa_wrong_code_reprompts(conn):
    client, state = _authz_app(conn)
    cid = _register(conn)
    params = {"client_id": cid, "redirect_uri": "https://claude.ai/cb", "state": "s",
              "code_challenge": "abc", "code_challenge_method": "S256"}
    lid = state.put_mfa((("P", "S"), "me@x.cz"), params, "garmin")
    csrf = state.csrf.issue()
    with patch.object(garmin_login, "resume_login", side_effect=Exception("wrong code")):
        r = client.post("/oauth/authorize", data={"csrf": csrf, "login_id": lid, "mfa_code": "000000"})
    assert r.status_code == 400
    assert "login_id" in r.text                          # re-prompts MFA form
    # Garmin shows its code page even after a wrong password and sends no code
    # then: the re-prompt says so and links back to the same OAuth request.
    assert "password was likely wrong" in r.text
    _assert_signin_link(r.text, params)


def _assert_signin_link(page: str, params: dict):
    href = html.unescape(re.search(r'<a href="([^"]*oauth/authorize\?[^"]*)"', page).group(1))
    path, _, query = href.partition("?")
    assert path == "/garmin/oauth/authorize"
    assert {k: v[0] for k, v in parse_qs(query).items()} == params


def test_mfa_verify_failure_restarts(conn):
    client, state = _authz_app(conn)
    cid = _register(conn)
    params = {"client_id": cid, "redirect_uri": "https://claude.ai/cb", "state": "s",
              "code_challenge": "abc", "code_challenge_method": "S256"}
    lid = state.put_mfa((("P", "S"), "me@x.cz"), params, "garmin")
    csrf = state.csrf.issue()
    with patch.object(garmin_login, "resume_login", return_value='{"t":1}'), \
         patch.object(garmin_login, "verify_tokens",
                      side_effect=garmin_login.GarminLoginError("bad")):
        r = client.post("/oauth/authorize", data={"csrf": csrf, "login_id": lid, "mfa_code": "123456"})
    assert r.status_code == 200
    assert "garmin_email" in r.text                      # back to the login form
    assert store.get_account_tokens(conn, "garmin", "me@x.cz", CONFIG.gateway_secret) is None  # not stored


def test_mfa_resume_login_error_restarts_login(conn):
    # base.py contract: resume_second_factor may raise LoginError = "start over";
    # the core must re-render the credential form, not 500
    from missingmcp.adapters.base import LoginError
    client, state = _authz_app(conn)
    cid = _register(conn)
    params = {"client_id": cid, "redirect_uri": "https://claude.ai/cb", "state": "s",
              "code_challenge": "abc", "code_challenge_method": "S256"}
    lid = state.put_mfa((("P", "S"), "me@x.cz"), params, "garmin")
    csrf = state.csrf.issue()
    with patch.object(ADAPTER, "resume_second_factor",
                      side_effect=LoginError("session vanished")):
        r = client.post("/oauth/authorize", data={"csrf": csrf, "login_id": lid, "mfa_code": "123456"})
    assert r.status_code == 200
    assert "garmin_email" in r.text                      # back to the login form


def test_token_exchange_bad_pkce(conn):
    cid = security.new_secret(8)
    store.create_client(conn, cid, store.hash_token("s"), ["https://claude.ai/cb"], None, "garmin")
    _, challenge = _pkce_pair()
    store.create_code(conn, store.hash_token("c2"), cid, "https://claude.ai/cb", challenge, "S256", "garmin", "me@x.cz")
    c = _token_app(conn)
    r = c.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": "c2", "redirect_uri": "https://claude.ai/cb",
        "client_id": cid, "client_secret": "s", "code_verifier": "WRONG",
    })
    assert r.status_code == 400


# --- Remote-adapter authorize flow: the generic core (form render, verify-then-
# persist, MFA adapter-scoping) driven through StubRemoteAdapter + fake upstream ---

import json
from conftest import StubRemoteAdapter


def _remote_authz(conn, fake_remote):
    cfg = load_config({"GATEWAY_SECRET": "z" * 40, "PUBLIC_URL": "https://gw.example.com"})
    adapter = StubRemoteAdapter(f"http://127.0.0.1:{fake_remote.port}/mcp")
    state = oauth.AuthState(security.CsrfStore())
    async def aget(request):
        return await oauth.authorize_get(request, adapter, state, conn, cfg)
    async def apost(request):
        return await oauth.authorize_post(request, adapter, state, conn, cfg)
    app = Starlette(routes=[
        Route("/oauth/authorize", aget, methods=["GET"]),
        Route("/oauth/authorize", apost, methods=["POST"]),
    ])
    cid = security.new_secret(8)
    store.create_client(conn, cid, "h", ["https://claude.ai/cb"], "Claude", "acme")
    return TestClient(app, follow_redirects=False), state, cfg, cid


def test_remote_authorize_get_renders_form(conn, fake_remote):
    client, _, _, cid = _remote_authz(conn, fake_remote)
    r = client.get("/oauth/authorize", params={
        "client_id": cid, "redirect_uri": "https://claude.ai/cb",
        "state": "xyz", "code_challenge": "abc", "code_challenge_method": "S256",
        "response_type": "code",
    })
    assert r.status_code == 200
    assert 'action="/acme/oauth/authorize"' in r.text
    assert "{OPERATOR}" not in r.text and "{OAUTH_FIELDS}" not in r.text  # placeholders filled
    assert 'name="csrf"' in r.text                       # hidden OAuth fields injected
    assert 'class="logo" href="/"' in r.text             # sign-in wears the shared site chrome
    assert '<meta name="robots" content="noindex">' in r.text   # never in search results


def test_remote_login_verifies_upstream_and_redirects(conn, fake_remote):
    client, state, cfg, cid = _remote_authz(conn, fake_remote)
    csrf = state.csrf.issue()
    r = client.post("/oauth/authorize", data={
        "csrf": csrf, "client_id": cid, "redirect_uri": "https://claude.ai/cb",
        "state": "xyz", "code_challenge": "abc", "code_challenge_method": "S256",
        "acme_user": "Me@X.cz", "acme_pass": "pw",
    })
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["state"] == ["xyz"] and q["code"]
    # verify() hit the upstream with the injected credential headers
    _, path, hdrs, _ = fake_remote.calls[-1]
    assert path == "/mcp" and hdrs.get("x-acme-user") == "Me@X.cz" and hdrs.get("x-acme-pass") == "pw"
    # blob persisted under the normalized key, credentials intact
    blob = store.get_account_tokens(conn, "acme", "me@x.cz", cfg.gateway_secret)
    assert json.loads(blob) == {"user": "Me@X.cz", "pass": "pw"}


def test_remote_verify_failure_rerenders_form_and_persists_nothing(conn, fake_remote):
    client, state, cfg, cid = _remote_authz(conn, fake_remote)
    fake_remote.response_status = 401                    # upstream rejects the credentials
    csrf = state.csrf.issue()
    r = client.post("/oauth/authorize", data={
        "csrf": csrf, "client_id": cid, "redirect_uri": "https://claude.ai/cb",
        "state": "xyz", "code_challenge": "abc", "code_challenge_method": "S256",
        "acme_user": "me@x.cz", "acme_pass": "wrong",
    })
    assert r.status_code == 200
    assert 'name="csrf"' in r.text                       # back to the login form
    assert "check your credentials" in r.text
    assert store.get_account_tokens(conn, "acme", "me@x.cz", cfg.gateway_secret) is None


def test_remote_invalid_login_input_rerenders_form(conn, fake_remote):
    client, state, cfg, cid = _remote_authz(conn, fake_remote)
    csrf = state.csrf.issue()
    r = client.post("/oauth/authorize", data={
        "csrf": csrf, "client_id": cid, "redirect_uri": "https://claude.ai/cb",
        "state": "xyz", "code_challenge": "abc", "code_challenge_method": "S256",
        "acme_user": "not-an-email", "acme_pass": "pw",
    })
    assert r.status_code == 200
    assert "Please enter a valid email address." in r.text
    assert not fake_remote.calls                         # rejected before touching the upstream


def test_mfa_login_id_from_another_adapter_is_rejected(conn, fake_remote):
    # AuthState is shared across adapter routes: a login_id minted mid-Garmin-MFA
    # must read as expired on another adapter's authorize endpoint, not crash the flow
    client, state, _, _ = _remote_authz(conn, fake_remote)
    params = {"client_id": "cg", "redirect_uri": "https://claude.ai/cb", "state": "s",
              "code_challenge": "abc", "code_challenge_method": "S256"}
    lid = state.put_mfa((("P", "S"), "me@x.cz"), params, "garmin")
    csrf = state.csrf.issue()
    r = client.post("/oauth/authorize", data={"csrf": csrf, "login_id": lid, "mfa_code": "123456"})
    assert r.status_code == 400
    assert "MFA session expired" in r.text


# --- upstream-OAuth login shape (C) — driven through StubUpstreamOAuthAdapter ---

from conftest import StubUpstreamOAuthAdapter


def _upstream_app(conn, adapter, cfg=CONFIG):
    state = oauth.AuthState(security.CsrfStore())

    async def aget(request):
        return await oauth.authorize_get(request, adapter, state, conn, cfg)

    async def cb(request):
        return await oauth.authorize_callback(request, adapter, state, conn, cfg)

    async def reg(request):
        return await oauth.register_client(request, conn, cfg, adapter)

    return TestClient(Starlette(routes=[
        Route("/oauth/register", reg, methods=["POST"]),
        Route("/oauth/authorize", aget, methods=["GET"]),
        Route("/oauth/callback", cb, methods=["GET"]),
    ]))


def _register_and_authorize(c):
    reg = c.post("/oauth/register", json={"redirect_uris": ["https://claude.ai/cb"]}).json()
    r = c.get("/oauth/authorize", params={
        "client_id": reg["client_id"], "redirect_uri": "https://claude.ai/cb",
        "state": "claude-state", "code_challenge": "c" * 43,
        "code_challenge_method": "S256"}, follow_redirects=False)
    return reg, r


def test_upstream_authorize_redirects_to_provider(conn):
    adapter = StubUpstreamOAuthAdapter()
    c = _upstream_app(conn, adapter)
    _reg, r = _register_and_authorize(c)
    assert r.status_code == 302
    loc = r.headers["location"]
    assert loc.startswith("https://upstream.example/auth?state=")
    assert len(loc.split("state=")[1]) >= 8        # WHOOP requires state >= 8 chars


def test_upstream_authorize_still_validates_client(conn):
    c = _upstream_app(conn, StubUpstreamOAuthAdapter())
    r = c.get("/oauth/authorize", params={
        "client_id": "nope", "redirect_uri": "https://claude.ai/cb",
        "state": "s", "code_challenge": "c" * 43, "code_challenge_method": "S256"},
        follow_redirects=False)
    assert r.status_code == 400


def test_upstream_callback_happy_path_persists_and_redirects(conn):
    adapter = StubUpstreamOAuthAdapter()
    c = _upstream_app(conn, adapter)
    _reg, r = _register_and_authorize(c)
    sid = r.headers["location"].split("state=")[1]
    r = c.get("/oauth/callback", params={"code": "up-code", "state": sid},
              follow_redirects=False)
    assert r.status_code == 302
    loc = r.headers["location"]
    assert loc.startswith("https://claude.ai/cb?")
    q = parse_qs(urlparse(loc).query)
    assert q["state"] == ["claude-state"] and q["code"]
    assert adapter.callbacks[0]["code"] == "up-code"
    blob = store.get_account_tokens(conn, "acmeauth", "me@x.cz", CONFIG.gateway_secret)
    assert blob is not None and "at" in blob       # persisted under the normalized email


def test_upstream_callback_unknown_state_is_400(conn):
    c = _upstream_app(conn, StubUpstreamOAuthAdapter())
    r = c.get("/oauth/callback", params={"code": "x", "state": "bogus"})
    assert r.status_code == 400
    assert "expired" in r.text


def test_upstream_callback_state_is_single_use(conn):
    adapter = StubUpstreamOAuthAdapter()
    c = _upstream_app(conn, adapter)
    _reg, r = _register_and_authorize(c)
    sid = r.headers["location"].split("state=")[1]
    assert c.get("/oauth/callback", params={"code": "x", "state": sid},
                 follow_redirects=False).status_code == 302
    assert c.get("/oauth/callback", params={"code": "x", "state": sid}).status_code == 400


def test_upstream_callback_denied_shows_error_page(conn):
    adapter = StubUpstreamOAuthAdapter()
    c = _upstream_app(conn, adapter)
    _reg, r = _register_and_authorize(c)
    sid = r.headers["location"].split("state=")[1]
    r = c.get("/oauth/callback", params={"error": "access_denied", "state": sid})
    assert r.status_code == 400
    assert "AcmeAuth" in r.text
    assert adapter.callbacks == []                 # exchange never attempted


def test_upstream_callback_login_error_shows_message(conn):
    adapter = StubUpstreamOAuthAdapter(fail_with="AcmeAuth is on fire")
    c = _upstream_app(conn, adapter)
    _reg, r = _register_and_authorize(c)
    sid = r.headers["location"].split("state=")[1]
    r = c.get("/oauth/callback", params={"code": "x", "state": sid})
    assert r.status_code == 400
    assert "AcmeAuth is on fire" in r.text
    assert store.get_account_tokens(conn, "acmeauth", "me@x.cz", CONFIG.gateway_secret) is None


def test_upstream_callback_unexpected_exception_is_400_not_500(conn):
    adapter = StubUpstreamOAuthAdapter()

    async def boom(query):
        raise RuntimeError("provider exploded")
    adapter.handle_callback = boom
    c = _upstream_app(conn, adapter)
    _reg, r = _register_and_authorize(c)
    sid = r.headers["location"].split("state=")[1]
    r = c.get("/oauth/callback", params={"code": "x", "state": sid})
    assert r.status_code == 400
    assert "sign-in failed" in r.text
    assert store.get_account_tokens(conn, "acmeauth", "me@x.cz", CONFIG.gateway_secret) is None


def test_upstream_callback_bounds_slow_verify(conn):
    # WhoopAdapter.verify does a blocking 15s httpx.get; the callback must bound
    # it off the loop (like the login/MFA verify paths) and, on timeout, show the
    # retry page instead of hanging or persisting an unverified blob.
    import time as _time
    import dataclasses
    cfg = dataclasses.replace(CONFIG, login_timeout=0.05)
    adapter = StubUpstreamOAuthAdapter()

    def _slow(blob):
        _time.sleep(0.4)  # far longer than the 0.05s deadline
        return "Acme User"
    adapter.verify = _slow

    c = _upstream_app(conn, adapter, cfg)
    _reg, r = _register_and_authorize(c)
    sid = r.headers["location"].split("state=")[1]
    r = c.get("/oauth/callback", params={"code": "x", "state": sid})
    assert r.status_code == 400
    assert "timed out" in r.text.lower()                 # honest timeout message
    assert store.get_account_tokens(conn, "acmeauth", "me@x.cz", CONFIG.gateway_secret) is None


def test_upstream_callback_verify_failure_blocks_persistence(conn):
    adapter = StubUpstreamOAuthAdapter()

    def bad_verify(blob):
        from missingmcp.adapters.base import LoginError
        raise LoginError("could not verify")
    adapter.verify = bad_verify
    c = _upstream_app(conn, adapter)
    _reg, r = _register_and_authorize(c)
    sid = r.headers["location"].split("state=")[1]
    r = c.get("/oauth/callback", params={"code": "x", "state": sid})
    assert r.status_code == 400
    assert "could not verify" in r.text
    assert store.get_account_tokens(conn, "acmeauth", "me@x.cz", CONFIG.gateway_secret) is None


# --- refresh tokens ---------------------------------------------------------

def _issue(conn, config=CONFIG, account="me@x.cz"):
    """Run a full code exchange; returns (client_id, secret, token response)."""
    cid, csecret = security.new_secret(8), "topsecret"
    store.create_client(conn, cid, store.hash_token(csecret), ["https://claude.ai/cb"], "Claude", "garmin")
    store.upsert_account(conn, "garmin", account, "{}", config.gateway_secret)
    verifier, challenge = _pkce_pair()
    store.create_code(conn, store.hash_token("c0"), cid, "https://claude.ai/cb", challenge, "S256",
                      "garmin", account)

    async def tok(request):
        return await oauth.token_exchange(request, conn, config)
    c = TestClient(Starlette(routes=[Route("/oauth/token", tok, methods=["POST"])]))
    r = c.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": "c0", "redirect_uri": "https://claude.ai/cb",
        "client_id": cid, "client_secret": csecret, "code_verifier": verifier})
    assert r.status_code == 200
    return cid, csecret, r.json(), c


def _refresh(c, cid, csecret, refresh_token):
    return c.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": cid,
                                        "client_secret": csecret, "refresh_token": refresh_token})


def _valid(conn, token):
    return store.account_key_for_token_hash(conn, store.hash_token(token))


def test_metadata_advertises_refresh_grant():
    assert oauth.metadata(CONFIG, ADAPTER)["grant_types_supported"] == [
        "authorization_code", "refresh_token"]


def test_registration_response_lists_the_refresh_grant(conn):
    # RFC 7591: an omitted grant_types means authorization_code only.
    r = _client_app(conn).post("/oauth/register", json={"redirect_uris": ["https://claude.ai/cb"]})
    assert r.json()["grant_types"] == ["authorization_code", "refresh_token"]


def test_code_exchange_issues_refresh_token(conn):
    _, _, body, _ = _issue(conn)
    assert body["refresh_token"] and body["refresh_token"] != body["access_token"]
    assert body["expires_in"] == CONFIG.access_token_ttl


def test_refresh_rotates_the_grant(conn):
    cid, csecret, first, c = _issue(conn)
    r = _refresh(c, cid, csecret, first["refresh_token"])
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    second = r.json()
    assert _valid(conn, second["access_token"]) == ("garmin", "me@x.cz")
    assert _valid(conn, first["access_token"]) is None          # old pair is dead
    assert _refresh(c, cid, csecret, first["refresh_token"]).json() == {"error": "invalid_grant"}
    third = _refresh(c, cid, csecret, second["refresh_token"])  # the new one works
    assert third.status_code == 200
    assert conn.execute("SELECT COUNT(*) FROM access_tokens").fetchone()[0] == 1


def test_refresh_works_after_the_access_token_expired(conn):
    cid, csecret, body, c = _issue(conn)
    conn.execute("UPDATE access_tokens SET expires_at=1")
    store.cleanup_expired_tokens(conn)                          # the reaper keeps a refreshable grant
    assert _valid(conn, body["access_token"]) is None
    r = _refresh(c, cid, csecret, body["refresh_token"])
    assert r.status_code == 200 and _valid(conn, r.json()["access_token"])


def test_refresh_rejects_expired_refresh_token(conn):
    cid, csecret, body, c = _issue(conn)
    conn.execute("UPDATE access_tokens SET expires_at=1, refresh_expires_at=1")
    assert _refresh(c, cid, csecret, body["refresh_token"]).status_code == 400
    store.cleanup_expired_tokens(conn)
    assert conn.execute("SELECT COUNT(*) FROM access_tokens").fetchone()[0] == 0


def test_refresh_is_bound_to_its_client(conn):
    cid, csecret, body, c = _issue(conn)
    other = security.new_secret(8)
    store.create_client(conn, other, store.hash_token("s2"), ["https://claude.ai/cb"], "X", "garmin")
    assert _refresh(c, other, "s2", body["refresh_token"]).json() == {"error": "invalid_grant"}
    assert _refresh(c, cid, "wrong", body["refresh_token"]).status_code == 401
    assert _refresh(c, cid, csecret, body["refresh_token"]).status_code == 200  # still intact


def test_refresh_fails_once_the_account_is_gone(conn):
    cid, csecret, body, c = _issue(conn)
    store.delete_account(conn, "garmin", "me@x.cz")
    assert _refresh(c, cid, csecret, body["refresh_token"]).json() == {"error": "invalid_grant"}
    assert conn.execute("SELECT COUNT(*) FROM access_tokens").fetchone()[0] == 0


def test_revoking_the_account_kills_its_refresh_tokens(conn):
    cid, csecret, body, c = _issue(conn)
    store.revoke_account(conn, "garmin", "me@x.cz")
    assert _refresh(c, cid, csecret, body["refresh_token"]).status_code == 400


def test_refresh_tokens_can_be_switched_off(conn):
    cfg = load_config({"GATEWAY_SECRET": "z" * 40, "PUBLIC_URL": "https://gw.example.com",
                       "REFRESH_TOKEN_TTL_DAYS": "0"})
    assert oauth.metadata(cfg, ADAPTER)["grant_types_supported"] == ["authorization_code"]
    cid, csecret, body, c = _issue(conn, cfg)
    assert "refresh_token" not in body
    assert _refresh(c, cid, csecret, "x").json() == {"error": "unsupported_grant_type"}
