from __future__ import annotations
import asyncio
import hmac
import html
import json
import time
from urllib.parse import urlencode
from starlette.responses import JSONResponse, HTMLResponse, RedirectResponse
from . import pages, store, security, telemetry
from .adapters.base import LoginError, SecondFactorError, SecondFactorNeeded, is_upstream_oauth
from .log import log, log_warn, log_error, log_exc


def _login_failed(adapter, reason: str) -> None:
    # Funnel event (spec ticket 05): reason is an error class, never error text
    # (upstream messages could echo user input). Personless by design — the
    # form email is UNVERIFIED here, and an identified event would let anyone
    # attach a stranger's address to a PostHog person. Identity attaches only
    # after adapter.verify() succeeds (login_succeeded / account_connected).
    telemetry.capture("login_failed",
                      properties={"adapter": adapter.name, "reason": reason})


def _grant_types(config) -> list[str]:
    return (["authorization_code", "refresh_token"] if config.refresh_token_ttl
            else ["authorization_code"])


def metadata(config, adapter) -> dict:
    base = f"{config.public_url}/{adapter.name}"
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": _grant_types(config),
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["client_secret_post"],
    }


def protected_resource_metadata(config, adapter) -> dict:
    # RFC 9728: points the MCP client at this resource's authorization server.
    base = config.public_url
    return {
        "resource": f"{base}/{adapter.name}/mcp",
        "authorization_servers": [f"{base}/{adapter.name}"],
    }


async def register_client(request, conn, config, adapter) -> JSONResponse:
    body = await security.read_body_limited(request)
    if body is None:
        return JSONResponse({"error": "request too large"}, status_code=413)
    try:
        data = json.loads(body or b"{}")
    except json.JSONDecodeError:
        return JSONResponse({"error": "invalid_client_metadata"}, status_code=400)
    uris = data.get("redirect_uris")
    if not isinstance(uris, list) or not uris or not all(isinstance(u, str) and u for u in uris):
        return JSONResponse({"error": "invalid_redirect_uri"}, status_code=400)
    client_id = security.new_secret(16)
    client_secret = security.new_secret(32)
    store.create_client(conn, client_id, store.hash_token(client_secret), uris,
                        data.get("client_name"), adapter.name)
    return JSONResponse(
        {
            "client_id": client_id,
            "client_id_issued_at": int(time.time()),
            "client_secret": client_secret,
            # RFC 7591 requires this (as a number) whenever a client_secret is
            # issued; 0 = never expires. Strict clients (oauth4webapi) reject
            # the registration response without it.
            "client_secret_expires_at": 0,
            "redirect_uris": uris,
            # RFC 7591: omitted means authorization_code only — a strict client
            # would then never use its refresh token.
            "grant_types": _grant_types(config),
            "token_endpoint_auth_method": "client_secret_post",
        },
        status_code=201,
    )


def _authorize_page(adapter, config) -> str:
    # {OPERATOR} is trusted HTML (escaped inside operator_html) — it must be
    # replaced into the raw template, never through _fill's escaping pass.
    # noindex: sign-in forms must not land in search results.
    # telemetry.web_head: posthog-js runs here too so the landing page's
    # anonymous cookie reaches the authorize POST (the ticket-03 stitch); the
    # bootstrap disables autocapture on /oauth/ paths — credential forms get
    # explicit pageviews only.
    return pages.render_page(
        adapter.authorize_template, f"Connect {adapter.display_name} — MissingMCP",
        noindex=True, extra_head=telemetry.web_head(config),
    ).replace("{OPERATOR}", pages.operator_html(config))


def _second_factor_fields(adapter, pending) -> dict:
    """Extra placeholders for the second-factor page, from the pending state —
    OPTIONAL adapter method, probed with getattr (like readiness_path): a device
    sign-in shows the user code and the link where it's approved."""
    fields = getattr(adapter, "second_factor_fields", None)
    return fields(pending) if fields else {}


def _second_factor_page(adapter, config) -> str:
    return pages.render_page(
        adapter.second_factor_template, f"{adapter.display_name} verification — MissingMCP",
        noindex=True, extra_head=telemetry.web_head(config),
    ).replace("{OPERATOR}", pages.operator_html(config))


class AuthState:
    def __init__(self, csrf):
        self.csrf = csrf
        self._mfa: dict[str, tuple] = {}   # login_id -> (pending, oauth_params, adapter, ts)

    def put_mfa(self, pending, oauth_params: dict, adapter_name: str) -> str:
        self._gc()
        lid = security.new_secret(18)
        self._mfa[lid] = (pending, oauth_params, adapter_name, time.monotonic())
        return lid

    def pop_mfa(self, login_id: str, adapter_name: str):
        # AuthState is shared by all adapter routes: a login_id minted by one
        # adapter's flow must read as expired on another's (state is consumed
        # either way — same as a replayed/expired id).
        self._gc()
        item = self._mfa.pop(login_id, None)
        if item is None:
            return None
        pending, params, owner, _ts = item
        if owner != adapter_name:
            return None
        return pending, params

    def _gc(self) -> None:
        now = time.monotonic()
        for k, (_p, _q, _a, ts) in list(self._mfa.items()):
            if now - ts > 300:
                self._mfa.pop(k, None)


def _fill(template: str, mapping: dict, error: str = "") -> str:
    out = template.replace("{ERROR}", f'<p class="err">{html.escape(error)}</p>' if error else "")
    for k, v in mapping.items():
        out = out.replace("{" + k + "}", html.escape(v, quote=True))
    return out


def _operator_fields(config) -> dict:
    return {
        "OPERATOR_EMAIL": f" ({config.operator_email})" if config.operator_email else "",
    }


def _oauth_hidden_fields(params: dict, csrf_token: str) -> str:
    """The CSRF + OAuth-param hidden inputs every adapter's authorize form must
    POST back — built once here so per-adapter templates can't drift apart."""
    fields = [
        ("csrf", csrf_token),
        ("client_id", params.get("client_id", "")),
        ("redirect_uri", params.get("redirect_uri", "")),
        ("state", params.get("state", "")),
        ("code_challenge", params.get("code_challenge", "")),
        ("code_challenge_method", params.get("code_challenge_method", "")),
    ]
    return "\n".join(
        f'  <input type="hidden" name="{n}" value="{html.escape(v, quote=True)}">'
        for n, v in fields
    )


def _mail_notice(params: dict) -> str:
    """The mail notice + choice on every credential form. People are told and
    can refuse where we get their address: the box starts ticked, unticking it
    opts out. An unticked box is simply absent from a POST, so `mail_choice`
    marks that the form offered it. The choice rides in `params` through MFA."""
    checked = "" if params.get("mail_optout") else " checked"
    return ('      <div class="mail"><input type="hidden" name="mail_choice" value="1">\n'
            f'        <label><input type="checkbox" name="mail_ok" value="1"{checked}> '
            '<span>Email me a few times a year: my own stats, tips and news about MissingMCP.com</span></label>\n'
            '        Untick if you don&rsquo;t want these. You can also unsubscribe anytime. '
            '<a href="/privacy" target="_blank" rel="noopener">Privacy</a></div>')


def render_authorize(params: dict, csrf_token: str, config, adapter, error: str = "") -> HTMLResponse:
    body = _fill(_authorize_page(adapter, config), {
        "AUTHORIZE_ACTION": f"/{adapter.name}/oauth/authorize",
        **_operator_fields(config),
    }, error)
    # after _fill: the fragment is HTML (must not be escaped) and its escaped
    # values must not be re-scanned for placeholders
    body = (body.replace("{MAIL_NOTICE}", _mail_notice(params))
            .replace("{OAUTH_FIELDS}", _oauth_hidden_fields(params, csrf_token)))
    return HTMLResponse(body)


def _signin_url(adapter, params: dict) -> str:
    """The credential form again, same OAuth request — the way out of the MFA
    page for someone whose code never comes (Garmin shows that page even after
    a wrong password, and only sends a code after a correct one)."""
    return f"/{adapter.name}/oauth/authorize?" + urlencode(params)


def _oauth_params_from(source) -> dict:
    refused = source.get("mail_choice") and not source.get("mail_ok")
    optout = {"mail_optout": "1"} if refused or source.get("mail_optout") else {}
    return {
        **optout,
        "client_id": source.get("client_id", ""),
        "redirect_uri": source.get("redirect_uri", ""),
        "state": source.get("state", ""),
        "code_challenge": source.get("code_challenge", ""),
        "code_challenge_method": source.get("code_challenge_method", ""),
    }


async def authorize_get(request, adapter, state, conn, config) -> HTMLResponse | RedirectResponse:
    params = _oauth_params_from(request.query_params)
    client = store.get_client(conn, params["client_id"])
    if client is None:
        # Two different reasons land here, and the advice for one is useless for
        # the other, so tell them apart by the shape of the value.
        if not security.looks_like_issued_client_id(params["client_id"]):
            # It cannot be a registration of ours. What it is, in practice, is
            # something the user typed into the client's optional "OAuth Client
            # ID" field — usually their own email — which makes the client skip
            # dynamic registration entirely and send that instead. Telling this
            # user to re-add the connector sends them round the same loop, which
            # is what they report back.
            log_error("authorize-client-id-not-dcr",
                      client_id=params["client_id"][:8])
            return HTMLResponse(
                "<h1>Leave the OAuth fields empty</h1>"
                "<p>Your client sent an <strong>OAuth Client ID</strong> that "
                "this server never issued, so there is nothing to sign in "
                "with. That happens when the connector was added with the "
                "optional <em>OAuth Client ID</em> / <em>OAuth Client Secret</em> "
                "fields filled in &mdash; they are not your account details, and "
                "this server hands them out automatically.</p>"
                "<p>To fix it: <strong>remove the connector</strong>, add it "
                "again with <strong>only the URL</strong>, and leave both OAuth "
                "fields blank. You sign in with your account on the next "
                "screen.</p>",
                status_code=400)
        # Claude/ChatGPT cache their DCR registration per org — when it's gone
        # (orphan sweep, DB reset), every retry dead-ends here until the user
        # re-adds the connector (which re-registers). Say so, and log it:
        # these GET 400s were previously invisible in the logs.
        log_error("authorize-unknown-client", client_id=params["client_id"][:8])
        return HTMLResponse(
            "<h1>Connector registration expired</h1>"
            "<p>Your AI client is using a registration this server no longer "
            "knows. To fix it: <strong>remove the connector</strong> in your "
            "client (Claude: Settings &rarr; Connectors &rarr; Remove), then "
            "<strong>add it again</strong> and sign in. Add it with "
            "<strong>only the URL</strong> &mdash; if you fill in the optional "
            "<em>OAuth Client ID</em> / <em>Client Secret</em> fields, you will "
            "land back here.</p>",
            status_code=400)
    if not security.validate_redirect_uri(params["redirect_uri"], client["redirect_uris"]):
        return HTMLResponse("invalid redirect_uri", status_code=400)
    if params["code_challenge_method"] != "S256" or not params["code_challenge"]:
        return HTMLResponse("PKCE S256 required", status_code=400)
    if is_upstream_oauth(adapter):
        full = _member_cap_page(request, adapter, conn, config)
        if full is not None:
            return full
        # No form of ours: stash Claude's OAuth params (same one-time TTL stash
        # as MFA, pending=None) and send the user to the provider. The stash id
        # rides in the provider's `state` and doubles as callback CSRF.
        sid = state.put_mfa(None, params, adapter.name)
        log("upstream-oauth-start", adapter=adapter.name, client_id=params["client_id"])
        return RedirectResponse(adapter.authorize_redirect_url(sid), status_code=302)
    return render_authorize(params, state.csrf.issue(), config, adapter)


def _subject_changed(conn, config, adapter, account_key: str, blob: str) -> bool:
    """True when this sign-in binds the account to a different upstream
    credential subject than the stored blob (adapter's optional
    `credential_subject(blob)`, probed with getattr like read_back). Needed where
    account_key is NOT proven by the upstream: the car connector's typed email.
    Without it, whoever connected first under someone else's email would keep a
    valid token after the real owner connects — and ride the owner's key."""
    subject = getattr(adapter, "credential_subject", None)
    if subject is None:
        return False
    old = store.get_account_tokens(conn, adapter.name, account_key, config.gateway_secret)
    if old is None:
        return False
    try:
        return subject(old) != subject(blob)
    except Exception:  # noqa: BLE001 - unreadable old blob: fail closed
        return True


def _finish(conn, config, params: dict, blob: str, adapter, account_key: str,
            request=None) -> RedirectResponse:
    # blob already verified by the caller (adapter.verify) before we persist
    adapter_name = adapter.name
    existed = store.account_exists(conn, adapter_name, account_key)
    if existed and _subject_changed(conn, config, adapter, account_key, blob):
        # new credential subject under the same account_key: every token and
        # pending code minted for the previous one dies before we persist.
        tokens = store.revoke_account(conn, adapter_name, account_key)
        codes = store.revoke_codes(conn, adapter_name, account_key)
        log_warn("account-subject-changed", adapter=adapter_name, account=account_key,
                 tokens_revoked=tokens, codes_revoked=codes)
    store.upsert_account(conn, adapter_name, account_key, blob, config.gateway_secret)
    if params.get("mail_optout"):
        # opt-out only: a ticked box never re-subscribes anyone
        store.add_unsubscribe(conn, account_key, "signin")
        log("unsubscribe", source="signin")  # never the address
    # The campaign outcome event + the web↔account stitch (spec tickets 03/05):
    # the browser's posthog-js cookie rides on this authorize request because
    # the form pages share the landing pages' domain.
    # `connect_status`, not `status`: the $mcp_* events already typed the
    # shared `status` property as numeric (HTTP codes), and PostHog's typed
    # reads coerce string values of a numeric property to NULL — the
    # new|returning split silently vanished until renamed (2026-07-21).
    telemetry.capture("account_connected", distinct_id=account_key,
                      properties={"adapter": adapter_name,
                                  "connect_status": "returning" if existed else "new"})
    if request is not None:
        anon = telemetry.anon_id_from_cookie(request.cookies)
        if anon and anon != account_key:
            telemetry.identify(account_key, anon)
    code = security.new_secret(32)
    store.create_code(
        conn, store.hash_token(code), params["client_id"], params["redirect_uri"],
        params["code_challenge"], params["code_challenge_method"], adapter_name, account_key,
    )
    sep = "&" if "?" in params["redirect_uri"] else "?"
    location = params["redirect_uri"] + sep + urlencode({"code": code, "state": params["state"]})
    return RedirectResponse(location, status_code=302)


async def _bounded(config, fn, *args):
    """Run a blocking adapter sign-in step (garminconnect does synchronous network
    I/O) off the event loop, capped at config.login_timeout. Without to_thread the
    call would freeze the single-node event loop for every user for the duration;
    without the cap a Garmin sign-in that Garmin is rate-limiting can block ~2
    minutes (observed: a 125s authorize POST before the client gave up → 499).
    Raises TimeoutError past the deadline (the abandoned thread finishes on its own)."""
    return await asyncio.wait_for(asyncio.to_thread(fn, *args), config.login_timeout)


def _timeout_message(adapter) -> str:
    # The sign-in keeps going in the background after this (and holds the
    # email's in-flight slot), so "try again" right away would be turned away.
    return (f"{adapter.display_name} sign-in timed out — the service may be "
            "rate-limiting new sign-ins. Wait a minute, then try again.")


async def authorize_post(request, adapter, state, conn, config) -> HTMLResponse | RedirectResponse:
    form = await request.form()
    has_login_id = bool(form.get("login_id"))
    log("authorize-post", step="mfa" if has_login_id else "login",
        has_csrf=bool(form.get("csrf")), client_id=form.get("client_id", ""))
    if not state.csrf.consume(form.get("csrf", "")):
        log_error("authorize-csrf-invalid", step="mfa" if has_login_id else "login")
        # A dead-end 400 here loses real sign-ins: the one-time token expires
        # while people hunt for credentials, and a double-submit burns it.
        # Re-render the sign-in form with a fresh token instead (the hidden
        # OAuth params round-trip through the form; values are html-escaped).
        return render_authorize(_oauth_params_from(form), state.csrf.issue(),
                                config, adapter,
                                error="Your session expired. Please sign in again.")

    # second-factor step (Garmin: MFA)
    if has_login_id:
        popped = state.pop_mfa(form["login_id"], adapter.name)
        if popped is None:
            log_error("mfa-session-missing", login_id=form.get("login_id", "")[:6])
            return HTMLResponse("MFA session expired, please start over", status_code=400)
        pending, params = popped
        client = store.get_client(conn, params["client_id"])
        if client is None or not security.validate_redirect_uri(params["redirect_uri"], client["redirect_uris"]):
            return HTMLResponse("invalid client/redirect_uri", status_code=400)
        try:
            log("mfa-resume-start", mfa_len=len(form.get("mfa_code", "")))
            t0 = time.monotonic()
            result = await _bounded(config, adapter.resume_second_factor, pending, form)
            log("mfa-resume-ok", tokens_len=len(result.blob or ""))
        except TimeoutError:  # resume hung (rate-limited upstream): start over
            log_warn("mfa-resume-timeout", ms=int((time.monotonic() - t0) * 1000),
                     timeout=config.login_timeout)
            _login_failed(adapter, "timeout")
            return render_authorize(params, state.csrf.issue(), config, adapter,
                                    _timeout_message(adapter))
        except SecondFactorError as e:  # wrong/expired code: re-prompt
            log_exc("mfa-resume-failed", e, error_type=type(e).__name__, error=str(e))
            _login_failed(adapter, "mfa_invalid")
            lid = state.put_mfa(e.state, params, adapter.name)
            body = _fill(_second_factor_page(adapter, config),
                         {"CSRF": state.csrf.issue(), "LOGIN_ID": lid,
                          "AUTHORIZE_ACTION": f"/{adapter.name}/oauth/authorize",
                          "SIGNIN_URL": _signin_url(adapter, params),
                          **_operator_fields(config),
                          **_second_factor_fields(adapter, e.state)},
                         str(e))
            return HTMLResponse(body, status_code=400)
        except LoginError as e:  # contract: "start over" — back to the credential form
            log_exc("mfa-resume-fatal", e, error=str(e))
            _login_failed(adapter, "mfa_fatal")
            return render_authorize(params, state.csrf.issue(), config, adapter, str(e))
        try:
            t0 = time.monotonic()
            name = await _bounded(config, adapter.verify, result.blob)
            log("mfa-verify-ok", name=name, ms=int((time.monotonic() - t0) * 1000))
        except TimeoutError:  # verification hung: start over
            log_warn("mfa-verify-timeout", ms=int((time.monotonic() - t0) * 1000),
                     timeout=config.login_timeout)
            _login_failed(adapter, "timeout")
            return render_authorize(params, state.csrf.issue(), config, adapter,
                                    _timeout_message(adapter))
        except LoginError as e:  # blob didn't authenticate: start over
            log_exc("mfa-verify-failed", e, error=str(e))
            _login_failed(adapter, "verify_failed")
            return render_authorize(params, state.csrf.issue(), config, adapter, str(e))
        log("authorize-finish", step="mfa")
        telemetry.capture("login_succeeded", distinct_id=result.account_key,
                          properties={"adapter": adapter.name, "step": "mfa"})
        return _finish(conn, config, params, result.blob, adapter, result.account_key,
                       request=request)

    # login step
    params = _oauth_params_from(form)
    client = store.get_client(conn, params["client_id"])
    if client is None or not security.validate_redirect_uri(params["redirect_uri"], client["redirect_uris"]):
        return HTMLResponse("invalid client/redirect_uri", status_code=400)
    try:
        log("login-start", email=adapter.login_hint(form))
        t0 = time.monotonic()
        result = await _bounded(config, adapter.start_login, form)
        log("login-start-result",
            status="needs_mfa" if isinstance(result, SecondFactorNeeded) else "ok",
            ms=int((time.monotonic() - t0) * 1000))
    except TimeoutError:  # sign-in hung (rate-limited upstream): let the user retry fast
        log_warn("login-start-timeout", ms=int((time.monotonic() - t0) * 1000),
                 timeout=config.login_timeout)
        _login_failed(adapter, "timeout")
        return render_authorize(params, state.csrf.issue(), config, adapter,
                                _timeout_message(adapter))
    except LoginError as e:
        log_exc("login-start-failed", e, reason=e.reason, error=str(e))
        _login_failed(adapter, e.reason)
        return render_authorize(params, state.csrf.issue(), config, adapter, str(e))
    except Exception as e:  # noqa: BLE001 - unexpected failure
        log_exc("login-start-failed", e, reason="unknown", error_type=type(e).__name__, error=str(e))
        _login_failed(adapter, "unknown")
        return render_authorize(params, state.csrf.issue(), config, adapter,
                                f"{adapter.display_name} sign-in failed, please try again.")
    if isinstance(result, SecondFactorNeeded):
        telemetry.capture("mfa_challenged", properties={"adapter": adapter.name})
        lid = state.put_mfa(result.state, params, adapter.name)
        body = _fill(_second_factor_page(adapter, config),
                     {"CSRF": state.csrf.issue(), "LOGIN_ID": lid,
                      "AUTHORIZE_ACTION": f"/{adapter.name}/oauth/authorize",
                      "SIGNIN_URL": _signin_url(adapter, params),
                      **_operator_fields(config),
                      **_second_factor_fields(adapter, result.state)}, "")
        return HTMLResponse(body)
    try:
        t0 = time.monotonic()
        name = await _bounded(config, adapter.verify, result.blob)
        log("login-verify-ok", name=name, ms=int((time.monotonic() - t0) * 1000))
    except TimeoutError:  # verification hung: let the user retry fast
        log_warn("login-verify-timeout", ms=int((time.monotonic() - t0) * 1000),
                 timeout=config.login_timeout)
        _login_failed(adapter, "timeout")
        return render_authorize(params, state.csrf.issue(), config, adapter,
                                _timeout_message(adapter))
    except LoginError as e:
        log_exc("login-verify-failed", e, error=str(e))
        _login_failed(adapter, "verify_failed")
        return render_authorize(params, state.csrf.issue(), config, adapter, str(e))
    log("authorize-finish", step="login")
    telemetry.capture("login_succeeded", distinct_id=result.account_key,
                      properties={"adapter": adapter.name, "step": "login"})
    return _finish(conn, config, params, result.blob, adapter, result.account_key,
                   request=request)


async def token_exchange(request, conn, config) -> JSONResponse:
    form = await request.form()
    log("token-exchange", grant_type=form.get("grant_type", ""),
        client_id=form.get("client_id", ""), redirect_uri=form.get("redirect_uri", ""))
    grant = form.get("grant_type")
    if grant not in _grant_types(config):
        log_error("token-bad-grant", grant_type=form.get("grant_type", ""))
        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)
    client = store.get_client(conn, form.get("client_id", ""))
    if client is None or not hmac.compare_digest(
        store.hash_token(form.get("client_secret", "")), client["client_secret_hash"]
    ):
        log_error("token-invalid-client", client_known=client is not None)
        return JSONResponse({"error": "invalid_client"}, status_code=401)
    if grant == "refresh_token":
        return _refresh(conn, config, form)
    row = store.consume_code(conn, store.hash_token(form.get("code", "")))
    if row is None:
        log_error("token-invalid-grant", reason="code_not_found_or_expired")
        return JSONResponse({"error": "invalid_grant"}, status_code=400)
    if row["client_id"] != form.get("client_id") or row["redirect_uri"] != form.get("redirect_uri"):
        log_error("token-invalid-grant", reason="client_or_redirect_mismatch")
        return JSONResponse({"error": "invalid_grant"}, status_code=400)
    if not security.verify_pkce(form.get("code_verifier", ""), row["code_challenge"], row["code_challenge_method"]):
        log_error("token-invalid-grant", reason="pkce_mismatch")
        return JSONResponse({"error": "invalid_grant"}, status_code=400)
    token, refresh = security.new_secret(32), _new_refresh(config)
    store.create_access_token(conn, store.hash_token(token), row["adapter"], row["account_key"],
                              form.get("client_id"), ttl=config.access_token_ttl,
                              refresh_hash=refresh and store.hash_token(refresh),
                              refresh_ttl=config.refresh_token_ttl)
    log("token-issued", account_key=row["account_key"])
    return _token_response(config, token, refresh)


def _new_refresh(config) -> str | None:
    return security.new_secret(32) if config.refresh_token_ttl else None


def _token_response(config, token: str, refresh: str | None) -> JSONResponse:
    resp = {"access_token": token, "token_type": "Bearer"}
    if config.access_token_ttl:
        resp["expires_in"] = config.access_token_ttl
    if refresh:
        resp["refresh_token"] = refresh
    # RFC 6749 §5.1: token responses must not be cached.
    return JSONResponse(resp, headers={"Cache-Control": "no-store"})


def _refresh(conn, config, form) -> JSONResponse:
    """grant_type=refresh_token: rotate the grant — new access + refresh token,
    the presented pair is dead. Without it, every device was logged out when
    its access token hit ACCESS_TOKEN_TTL_DAYS, active or not (2026-12: the
    September sign-up wave expiring one by one)."""
    token, refresh = security.new_secret(32), security.new_secret(32)
    result = store.rotate_refresh_token(
        conn, store.hash_token(form.get("refresh_token", "")), form.get("client_id", ""),
        store.hash_token(token), store.hash_token(refresh),
        config.access_token_ttl, config.refresh_token_ttl)
    if isinstance(result, str):
        log_error("token-invalid-grant", reason=result)
        return JSONResponse({"error": "invalid_grant"}, status_code=400)
    log("token-refreshed", adapter=result[0], account_key=result[1])
    return _token_response(config, token, refresh)


def _member_cap_page(request, adapter, conn, config) -> HTMLResponse | None:
    """Our own "full" page when the upstream app's member cap is reached
    (adapter's optional `member_cap`, probed with getattr). WHOOP enforces its
    tier cap silently — a new member gets "Session Expired" at WHOOP and never
    reaches our callback, so without this the outage is invisible in our logs
    (2026-11-05..12-03). Our account count is only an approximation of the
    upstream's (a WHOOP-side revoke is noticed at the next refresh), and a returning
    member may still get in when a slot is free, so the page links through:
    `continue=1` skips the gate. Don't promise them a slot: at the cap WHOOP
    seems to refuse returning members too (2026-12). Returns None to proceed."""
    cap = getattr(adapter, "member_cap", 0) or 0
    if not cap or request.query_params.get("continue") == "1":
        return None
    accounts = store.count_accounts(conn, adapter.name)
    if accounts < cap:
        return None
    log_warn("upstream-oauth-full", adapter=adapter.name, accounts=accounts, cap=cap)
    cont = (f"/{adapter.name}/oauth/authorize?"
            + urlencode([*request.query_params.multi_items(), ("continue", "1")]))
    body = _fill(pages.render_page("upstream_full.html",
                                   f"Connect {adapter.display_name} — MissingMCP",
                                   noindex=True),
                 {"DISPLAY_NAME": adapter.display_name, "CONTINUE_URL": cont,
                  **_operator_fields(config)}
                 ).replace("{OPERATOR}", pages.operator_html(config))
    return HTMLResponse(body, status_code=200)


def _upstream_error(config, adapter, message: str) -> HTMLResponse:
    # noindex like the sign-in forms; {OPERATOR} is trusted HTML, replaced
    # after _fill's escaping pass (same rule as _authorize_page).
    body = _fill(pages.render_page("upstream_error.html",
                                   f"Connect {adapter.display_name} — MissingMCP",
                                   noindex=True),
                 {"DISPLAY_NAME": adapter.display_name, **_operator_fields(config)},
                 message
                 ).replace("{OPERATOR}", pages.operator_html(config))
    return HTMLResponse(body, status_code=400)


async def authorize_callback(request, adapter, state, conn, config) -> HTMLResponse | RedirectResponse:
    """The provider's redirect back (login shape C). Pop-once state lookup,
    re-validate the DCR client, exchange the code via the adapter, then the
    standard verify-then-persist finish."""
    q = request.query_params
    popped = state.pop_mfa(q.get("state", ""), adapter.name)
    if popped is None:
        log_warn("upstream-oauth-callback", adapter=adapter.name, status="expired")
        return _upstream_error(config, adapter,
                               "This sign-in link expired — go back to your AI assistant and try connecting again.")
    _pending, params = popped
    client = store.get_client(conn, params["client_id"])
    if client is None or not security.validate_redirect_uri(params["redirect_uri"],
                                                            client["redirect_uris"]):
        return HTMLResponse("invalid client/redirect_uri", status_code=400)
    if q.get("error") or not q.get("code"):
        # the user declined at the provider — expected, not an anomaly
        log_warn("upstream-oauth-callback", adapter=adapter.name, status="denied",
                 reason=q.get("error", "no_code"))
        _login_failed(adapter, "denied")
        return _upstream_error(config, adapter,
                               f"{adapter.display_name} declined the connection — go back to your AI assistant and try again.")
    try:
        result = await adapter.handle_callback(q)
        # verify is a blocking network step (WhoopAdapter.verify does a 15s
        # httpx.get) — bound it off the loop exactly like the login/MFA paths,
        # so a rate-limiting provider can't freeze the single-node event loop.
        t0 = time.monotonic()
        name = await _bounded(config, adapter.verify, result.blob)
        log("upstream-verify-ok", name=name, ms=int((time.monotonic() - t0) * 1000))
    except TimeoutError:  # verify hung (rate-limited provider): send the user back to retry
        log_warn("upstream-verify-timeout", adapter=adapter.name, timeout=config.login_timeout)
        _login_failed(adapter, "timeout")
        return _upstream_error(config, adapter, _timeout_message(adapter))
    except LoginError as e:
        log_exc("upstream-oauth-callback", e, adapter=adapter.name, status="error",
                error=str(e))
        _login_failed(adapter, "callback_error")
        return _upstream_error(config, adapter, str(e))
    except Exception as e:  # noqa: BLE001 - unexpected failure (network, provider bug)
        log_exc("upstream-oauth-callback", e, adapter=adapter.name, status="error",
                error_type=type(e).__name__, error=str(e))
        _login_failed(adapter, "unknown")
        return _upstream_error(config, adapter,
                               f"{adapter.display_name} sign-in failed, please try again.")
    log("upstream-oauth-callback", adapter=adapter.name, status="ok")
    log("authorize-finish", step="upstream")
    telemetry.capture("login_succeeded", distinct_id=result.account_key,
                      properties={"adapter": adapter.name, "step": "upstream"})
    return _finish(conn, config, params, result.blob, adapter, result.account_key,
                   request=request)
