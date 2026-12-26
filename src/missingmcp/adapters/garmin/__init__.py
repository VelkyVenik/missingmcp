from __future__ import annotations
import json
import os
import time
from typing import Mapping
from ...log import log
from ..base import (LoginError, LoginOk, SecondFactorError, SecondFactorNeeded,
                    normalize_account_key)
from . import egress, login
from .egress import EgressPool, SsoBreaker  # noqa: F401 - SsoBreaker re-exported
from .login import _SKIP_WHEN_PROXIED


def _attempt_message(egress_label: str, outcome: str) -> str:
    """Log UIs index/display `message` (Railway's did); without it, structured
    events like garmin-login-attempt are invisible in text search (ops saw
    only garminconnect's bridged 'Login failed:…' lines on 2026-10-05)."""
    return f"garmin login via {egress_label}: {outcome}"


class GarminWorkerForward:
    """WorkerForward strategy for the unmodified garmin-mcp worker: its documented
    CLI + env contract (GARMIN_MCP_* / GARMINTOKENS) and token-file materialization.

    ``readiness_path`` tells WorkerManager to poll the worker's ``/readyz``
    (garmin_mcp ≥ 8e809d8) after ``/healthz``: upstream reports only
    ``ready`` / ``pending`` / ``failed`` — MFA, password-reset, and rate-limit
    outcomes belong to the gateway's interactive form-login path, not the
    worker's token-based startup.

    ``stateless`` (GARMIN_MCP_STATELESS_HTTP, garmin_mcp ≥ e79df6f) runs the
    worker without MCP sessions, so a replaced worker still serves the
    client's old ``Mcp-Session-Id``. No garmin tool uses session state."""

    # Optional WorkerForward hook — probed with getattr like read_back.
    readiness_path = "/readyz"
    # Optional WorkerForward hook — probed with getattr by the proxy. Tools that
    # parse FIT files in pure Python: seconds of a full core per call.
    heavy_tools = frozenset({"get_activity_fit_data", "get_activity_fit_messages",
                             "get_activity_resampled_stream", "get_power_duration_curve"})

    # Optional WorkerForward hook — probed with getattr by the proxy. Newer
    # clients open with server/discover, which the worker's SDK (mcp<2) rejects:
    # ~24 % of all requests and a third of all worker boots (2026-12-26).
    unsupported_methods = frozenset({"server/discover"})

    # Tools that read or write files on the worker's own disk. Upstream is built
    # for one person on their own computer; here every worker shares one
    # filesystem, so an export would stay on the server, within reach of another
    # account's upload_course. Never registered (gen_garmin_tools.py reads this).
    file_tools = frozenset({"download_activity_file", "download_course_gpx",
                            "set_fit_download_dir", "upload_course"})

    def __init__(self, config):
        self._cfg = config
        # Optional WorkerForward hook — probed with getattr by the proxy.
        self.stateless = config.garmin_stateless_http

    def command(self) -> list[str]:
        return self._cfg.garmin_mcp_cmd

    def _tool_filter_env(self) -> dict[str, str]:
        """garmin_mcp ignores its denylist when an allowlist is set, so the file
        tools have to leave an operator's own allowlist too."""
        def names(var: str) -> set[str]:
            return {n.strip().lower() for n in os.environ.get(var, "").split(",") if n.strip()}

        env = {"GARMIN_DISABLED_TOOLS":
               ",".join(sorted(self.file_tools | names("GARMIN_DISABLED_TOOLS")))}
        if allowed := names("GARMIN_ENABLED_TOOLS"):
            # Nothing left: "," makes the worker refuse to start, "" would allow all.
            env["GARMIN_ENABLED_TOOLS"] = ",".join(sorted(allowed - self.file_tools)) or ","
        return env

    def env(self, port: int, workdir: str) -> dict[str, str]:
        return {
            **self._tool_filter_env(),
            "GARMIN_MCP_TRANSPORT": "streamable-http",
            "GARMIN_MCP_HOST": "127.0.0.1",
            "GARMIN_MCP_PORT": str(port),
            "GARMINTOKENS": workdir,
            # Always explicit: overrides whatever the gateway's own environment
            # holds, so the gateway config stays the single switch.
            "GARMIN_MCP_STATELESS_HTTP": "true" if self.stateless else "false",
        }

    def materialize(self, blob: str, workdir: str) -> None:
        path = os.path.join(workdir, "garmin_tokens.json")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(blob)

    def read_back(self, workdir: str) -> str | None:
        # garth (inside the worker) rewrites this file when Garmin rotates the
        # refresh token, and it may not write atomically — a torn file must
        # never reach the store, so anything unparseable reads as "nothing".
        path = os.path.join(workdir, "garmin_tokens.json")
        try:
            with open(path, encoding="utf-8") as f:
                content = f.read()
            json.loads(content)
        except (OSError, ValueError):
            return None
        return content


def _login_error_message(reason: str) -> str:
    if reason == "blocked":
        # Garmin (via Cloudflare) rate-limits fresh logins on the mobile SSO
        # endpoint — per-account, not per-IP (garth#217, garminconnect#344) — and
        # the widget/portal fallback can flake. Not the user's fault; a retry usually works.
        return ("Garmin is temporarily rate-limiting new sign-ins (a limit on "
                "Garmin's side, not your password). Please wait a couple of minutes and try again.")
    if reason == "auth":
        return "Garmin didn't accept that email and password — check them and try again."
    if reason == "egress":
        # Every route is down on our side; nothing reached Garmin.
        return ("Sign-in is temporarily unavailable on our side (not your password, "
                "and not Garmin). Please try again in a few minutes.")
    if reason == "password_reset":
        return ("Garmin wants you to set a new password first. Sign in once at "
                "connect.garmin.com, then come back and try again.")
    return "Garmin sign-in failed, please try again."


# A sign-in blocked on a just-tripped egress is retried once on the next route
# within the same call (hydra-ops 02) — only if the first attempt left enough
# of the 75 s login_timeout for a second one (a blocked attempt through a
# proxy usually fails in well under 30 s).
_BLOCKED_FAILOVER_BUDGET_S = 35.0

# failing-logins map, "Choose the throttle policy": the two new turn-aways.
_IN_FLIGHT_MESSAGE = ("A sign-in for this Garmin account is already in progress. "
                      "Wait a minute, then try again.")
_POST_CONNECT_MESSAGE = ("This Garmin account was just connected. If you're adding "
                         "another device, try again in two minutes.")


class GarminAdapter:
    name = "garmin"
    display_name = "Garmin"
    authorize_template = "authorize.html"
    second_factor_template = "mfa.html"
    landing_template = "garmin.html"

    def __init__(self, config):
        self.forward = GarminWorkerForward(config)
        self.pool = EgressPool(config.garmin_sso_proxy)
        if self.pool.proxied:
            labels = ",".join(r.label for r in self.pool.routes)
            log("garmin-sso-proxy", egress=labels,
                message=f"garmin SSO egress routes: {labels}")

    def login_hint(self, form: Mapping[str, str]) -> str:
        return form.get("garmin_email", "")

    def start_login(self, form: Mapping[str, str]) -> LoginOk | SecondFactorNeeded:
        email = form.get("garmin_email", "")
        account = normalize_account_key(email)
        held = self.pool.hold_remaining(account)
        if held > 0:
            # Just connected: a double submit or a second device would only
            # send Garmin a repeat sign-in of this email (failing-logins map).
            log("login-breaker-reject", remaining_s=int(held), scope="post_success",
                account=account,
                message=f"garmin login rejected (post-connect hold {int(held)}s)")
            raise LoginError(_POST_CONNECT_MESSAGE, reason="blocked")
        remaining = self.pool.account_remaining(account)
        if remaining > 0:
            # Garmin is limiting this very account (any IP would do the same):
            # answer fast instead of spending ~30s of strategies on it.
            log("login-breaker-reject", remaining_s=int(remaining), scope="account",
                account=account,
                message=f"garmin login rejected (account cooldown {int(remaining)}s)")
            raise LoginError(_login_error_message("blocked"), reason="blocked")
        # One route (and so one breaker) per attempt: an abandoned (timed-out)
        # thread must trip the breaker of the egress its attempt actually
        # used, never whatever is preferred by the time it finishes.
        route = self.pool.pick(account)
        if route is None:
            # Every egress is cooling down: fail fast with the same message and
            # reason as a live "blocked" failure, so the form copy and the
            # triage classification stay identical — minus the 30s of doomed
            # strategies each attempt would otherwise fire at the limiter.
            wait = int(self.pool.min_remaining())
            log("login-breaker-reject", remaining_s=wait, scope="egress",
                account=account,
                message=f"garmin login rejected (all egresses cooling {wait}s)")
            raise LoginError(_login_error_message("blocked"), reason="blocked")
        if not self.pool.begin(account):
            # One sign-in per email at a time: overlapping attempts (a resubmit
            # while the first still runs — even after its form timed out) were
            # the main avoidable traffic the account cooldown can't stop.
            log("login-breaker-reject", remaining_s=0, scope="in_flight", account=account,
                message="garmin login rejected (sign-in already in flight)")
            raise LoginError(_IN_FLIGHT_MESSAGE, reason="blocked")
        password = form.get("garmin_password", "")
        t0 = time.monotonic()
        failed_over = False     # already retried a "blocked" on another route
        try:
            while True:
                skip = _SKIP_WHEN_PROXIED if route.proxy else None
                try:
                    # Runs on a to_thread worker to completion even when the
                    # form gives up: end() in the finally below frees the slot
                    # only once Garmin has really answered.
                    with egress.via(route.proxy):
                        result = login.start_login(email, password, skip_strategies=skip)
                    break
                except login.GarminLoginError as e:
                    reason = getattr(e, "reason", "unknown")
                    self.pool.note(route, reason)
                    # `page`: the SSO page title Garmin answered with (a fixed
                    # Garmin string, never user input) — evidence for the
                    # auth/blocked split.
                    log("garmin-login-attempt", account=account, egress=route.label,
                        egress_ip=route.egress_ip, outcome=reason,
                        page=getattr(e, "page", None),
                        message=_attempt_message(route.label, reason))
                    if reason == "egress":
                        # Our proxy is down, Garmin never saw the request: rest
                        # the egress, leave the account alone, and carry the
                        # same sign-in to the next route right away.
                        rest = self.pool.record_down(route)
                        log("login-breaker-open", cooldown_s=int(rest), scope="egress_down",
                            egress=route.label, account=account,
                            message=(f"garmin egress {route.label} down, resting "
                                     f"{int(rest)}s"))
                        nxt = self.pool.pick(account)
                        if nxt is not None:
                            route = nxt
                            continue
                    if reason in ("auth", "password_reset"):
                        # Garmin answered with a real page: the egress is healthy.
                        self.pool.record_ok(route)
                    if reason == "blocked":
                        # The account always cools down; the egress only once
                        # several accounts are blocked on it (an IP-level
                        # limit) — then its accounts move to their next route.
                        scope = self.pool.record_blocked(route, account,
                                                         failover=failed_over)
                        cooldown = (route.rest_s if scope == "egress"
                                    else egress.ACCOUNT_COOLDOWN_S)
                        log("login-breaker-open", cooldown_s=int(cooldown), scope=scope,
                            egress=route.label, account=account,
                            message=(f"garmin {scope} breaker open on {route.label} "
                                     f"for {int(cooldown)}s"))
                        # The egress just closed on this very attempt: the
                        # block is most likely the IP's, not the account's,
                        # so give the user one try on the next route instead
                        # of an error (a burned IP costs an attempt, not a
                        # user). Once only — a second block is the account's.
                        if (scope == "egress" and not failed_over
                                and time.monotonic() - t0 < _BLOCKED_FAILOVER_BUDGET_S):
                            nxt = self.pool.pick(account)
                            if nxt is not None:
                                failed_over = True
                                route = nxt
                                continue
                    raise LoginError(_login_error_message(reason), reason=reason) from e
        finally:
            del password  # never retained beyond the login call
            self.pool.end(account)
        self.pool.record_ok(route)
        self.pool.note(route, result.status)
        log("garmin-login-attempt", account=account, egress=route.label,
            egress_ip=route.egress_ip, outcome=result.status,
            message=_attempt_message(route.label, result.status))
        if result.status == "needs_mfa":
            return SecondFactorNeeded(state=(result.pending, email, route.proxy))
        self.pool.mark_connected(account)
        return LoginOk(account_key=account, blob=result.tokens_json)

    def resume_second_factor(self, state: object, form: Mapping[str, str]) -> LoginOk:
        # The MFA step must leave through the egress the sign-in started on
        # (same Garmin session); it bypasses the breakers deliberately — a
        # pending session already passed the portal.
        pending, email, *rest = state
        proxy = rest[0] if rest else None
        try:
            with egress.via(proxy):
                tokens = login.resume_login(pending, form.get("mfa_code", ""))
        except Exception as e:  # noqa: BLE001 - wrong/expired code: caller re-prompts
            # Garmin shows its code page even after a wrong password (and
            # sends no code then), so a failing code often means the
            # credentials were wrong — say so, not just "try again".
            raise SecondFactorError(
                "That code didn't work. If you never received a code, your Garmin "
                "email or password was likely wrong. Go back and sign in again.",
                state=state) from e
        account = normalize_account_key(email)
        self.pool.mark_connected(account)   # MFA finished: a real connection
        return LoginOk(account_key=account, blob=tokens)

    def verify(self, blob: str) -> str:
        # Token verify talks to Garmin's API/token hosts, not the SSO portal,
        # but rides the same egress preference as sign-in for consistency.
        route = self.pool.pick("") or self.pool.routes[0]
        try:
            with egress.via(route.proxy):
                return login.verify_tokens(blob)
        except login.GarminLoginError as e:
            raise LoginError("Garmin sign-in could not be verified") from e
