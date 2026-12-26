"""Operator mail campaigns through Postmark (broadcast message stream).

A campaign is created and started by the operator (scripts/campaign.py); this
module drains it from the app lifespan loop — a small batch per tick, capped
per rolling 24h, so a 3k-recipient announcement goes out
over days without anyone babysitting it. Progress is reported only as
structured log events (campaign-batch / -daily-cap / -auto-paused / -done /
-send-unknown / -run-failed): operator tooling watches the log stream, nothing
is mailed or posted to the operator.

The send ledger (store.campaign_sends) is the safety net: one row per
recipient, `sending` written BEFORE the API call, so a recipient is mailed at
most once — an interrupted or ambiguous send (timeout, 5xx) parks as `unknown`
for the operator to decide (scripts/campaign.py requeue-unknown), never an
automatic re-send. Failures are told apart by whose fault they are: a
recipient-specific rejection (invalid address) costs that recipient an attempt
and the batch moves on; an account-wide one (bad token, quota, rate limit, outage)
costs nobody anything and pauses the whole mailer for ERROR_BACKOFF.

Postmark accepts a mail first and learns about bounces, spam complaints and its
own unsubscribe link later. So the stream's suppression list is read before
sending (every SYNC_EVERY): opt-outs and complaints become our global
unsubscribes, bounces are counted, and either one can auto-pause the campaign.
If the list can't be read, nothing is sent.

Same shape as backup.py / report.py: a `Mailer` with enabled/due/run, whose
run() never raises and works on its own DB connection (it executes in a worker
thread via asyncio.to_thread). Never log a recipient address — provider error
text is passed through `redact` first.
"""
from __future__ import annotations
import html
import re
import sqlite3
import time
from datetime import datetime, timezone
import httpx
from . import mailtext, recap, store
from .log import log, log_exc, log_warn

BATCH = 10                  # mails per lifespan tick (~60s) — gentle pacing
QUOTA_WINDOW = 24 * 3600    # MAIL_DAILY_CAP covers a rolling 24h window
RUN_BUDGET = 30.0           # wall-clock seconds per run — never stall the lifespan loop
MAX_ATTEMPTS = 3            # recipient-specific rejections before it is marked failed
ERROR_BACKOFF = 15 * 60     # seconds to pause after an account-wide error or a maybe-sent
BOUNCE_MIN_ATTEMPTS = 50    # auto-pause guard: only judge after this many sends...
BOUNCE_MAX_RATE = 0.05      # ...and pause above this hard-bounce rate
COMPLAINT_MIN = 3           # spam complaints: pause from this many...
COMPLAINT_MAX_RATE = 0.001  # ...if they are also above this rate
SYNC_EVERY = 10 * 60        # seconds between reads of the provider's suppression list

# Postmark ErrorCodes about one recipient; every other one is about the account
_INVALID_RECIPIENT = 300
_INACTIVE_RECIPIENT = 406   # on the stream's suppression list — nothing was sent
_EMAIL_RE = re.compile(r"[^\s<>\"'@,;:]+@[^\s<>\"'@,;:]+")
_UTC_FMT = "%Y-%m-%d %H:%M:%S"   # matches SQLite datetime('now')


class MailError(Exception):
    """A send that did not succeed.
    `maybe_sent`: the request may have reached the provider (timeout, 5xx) —
    never retry blindly. `recipient_fault`: the provider rejected this
    recipient specifically — retry it a few times, the rest of the batch is
    unaffected. Neither: an account-wide problem — retry later, charge nobody."""

    def __init__(self, message: str, *, maybe_sent: bool = False,
                 recipient_fault: bool = False, code: int = 0):
        super().__init__(message)
        self.maybe_sent = maybe_sent
        self.recipient_fault = recipient_fault
        self.code = code            # Postmark ErrorCode, 0 = none


def redact(text: str) -> str:
    """Strip email addresses from provider error text before it is logged."""
    return _EMAIL_RE.sub("<email>", text)


def unsubscribe_url(public_url: str, token: str) -> str:
    return f"{public_url}/unsubscribe?t={token}"


def render_text(body: str, unsub_url: str) -> str:
    """Campaign body + the unsubscribe footer (plain text)."""
    return (f"{body.rstrip()}\n\n--\n"
            "You're getting this because you signed up at MissingMCP (missingmcp.com).\n"
            f"Unsubscribe: {unsub_url}\n")


def render(conn, public_url: str, subject: str, body: str, email: str, unsub_url: str,
           person: recap.Recap | None = None) -> tuple[str, str | None]:
    """(text, html) of one recipient's mail; html is None for a plain-text campaign.
    `person` overrides the recipient's own recap (campaign.py test --sample)."""
    if not mailtext.is_rich(body):
        return render_text(body, unsub_url), None
    if person is None and mailtext.needs_recap(body):
        person = recap.load(conn, email)
    footer = ("You're getting this because you signed up at MissingMCP (missingmcp.com). "
              f'<a href="{html.escape(unsub_url)}" style="color:#777777;">Unsubscribe</a>')
    return (render_text(mailtext.to_text(body, person, public_url), unsub_url),
            mailtext.to_html(body, person, public_url, subject, footer))


def list_unsubscribe_headers(unsub_url: str, reply_to: str) -> dict:
    """RFC 2369 + RFC 8058 one-click headers (Gmail/Yahoo bulk-sender rules)."""
    targets = [f"<{unsub_url}>"]
    if reply_to:
        targets.append(f"<mailto:{reply_to}?subject=unsubscribe>")
    return {"List-Unsubscribe": ", ".join(targets),
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}


def _call(config, method: str, path: str, **kw) -> dict:
    """One blocking Postmark call; the JSON body of a success, else MailError."""
    try:
        r = httpx.request(method, f"{config.mail_api_base}{path}", timeout=20.0,
                          headers={"Accept": "application/json",
                                   "X-Postmark-Server-Token": config.postmark_server_token}, **kw)
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        raise MailError(f"connect: {type(e).__name__}") from e
    except httpx.HTTPError as e:   # timeout / reset after the request left
        raise MailError(f"transport: {type(e).__name__}", maybe_sent=True) from e
    if r.status_code >= 500:
        raise MailError(f"HTTP {r.status_code}", maybe_sent=True)
    try:
        data = r.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise MailError(f"HTTP {r.status_code}: unexpected body",
                        maybe_sent=r.status_code < 400)
    code = data.get("ErrorCode") or 0
    if r.status_code >= 400 or code:
        raise MailError(f"HTTP {r.status_code}: {code}: {data.get('Message')}", code=code,
                        recipient_fault=code == _INVALID_RECIPIENT)
    return data


def send(config, to: str, subject: str, text: str, headers: dict | None = None,
         html_body: str | None = None) -> dict:
    """Blocking send of one mail: {"status": "sent" | "suppressed", "message_id"}.
    "sent" = accepted; a bounce shows up later (sync_suppressions). Raises MailError."""
    sender = config.mail_from
    if config.mail_from_name:
        name = config.mail_from_name.replace("\\", "").replace('"', "")
        sender = f'"{name}" <{sender}>'
    payload = {"From": sender, "To": to, "Subject": subject, "TextBody": text,
               "MessageStream": config.postmark_stream,
               "TrackOpens": False, "TrackLinks": "None"}
    if config.mail_reply_to:
        payload["ReplyTo"] = config.mail_reply_to
    if html_body:
        payload["HtmlBody"] = html_body
    if headers:
        payload["Headers"] = [{"Name": k, "Value": v} for k, v in headers.items()]
    try:
        data = _call(config, "POST", "/email", json=payload)
    except MailError as e:
        if e.code == _INACTIVE_RECIPIENT:
            return {"status": "suppressed", "message_id": None}
        raise
    return {"status": "sent", "message_id": data.get("MessageID")}


def sync_suppressions(config, conn, campaign_id: int) -> None:
    """Bring the stream's whole suppression list into our DB: opt-outs and spam
    complaints as global unsubscribes, hard bounces onto this campaign's ledger."""
    data = _call(config, "GET", f"/message-streams/{config.postmark_stream}/suppressions/dump")
    added = {"provider": 0, "complaint": 0, "bounced": 0}
    for s in data.get("Suppressions") or []:
        email = s["EmailAddress"].strip().lower()
        if s["SuppressionReason"] == "HardBounce":
            added["bounced"] += store.mark_bounced(conn, campaign_id, email)
        elif not store.is_unsubscribed(conn, email):
            source = "complaint" if s["SuppressionReason"] == "SpamComplaint" else "provider"
            store.add_unsubscribe(conn, email, source)
            added[source] += 1
    if any(added.values()):
        log("campaign-suppressions", **added)


def _utc_str(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime(_UTC_FMT)


def _parse_utc(s: str) -> float:
    return datetime.strptime(s, _UTC_FMT).replace(tzinfo=timezone.utc).timestamp()


def open_rw(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


class Mailer:
    """Drains the active campaign from the lifespan loop. Process-local pacing
    state only (next allowed run, last cap log); everything durable lives in
    the ledger, so a redeploy just resumes."""

    def __init__(self, config, clock=time.time, monotonic=time.monotonic):
        self._cfg = config
        self._clock = clock
        self._monotonic = monotonic
        self._next_at = 0.0
        self._synced_at = None     # last successful suppression sync
        self._cap_logged = None    # (campaign slug, when) of the last cap event

    @property
    def enabled(self) -> bool:
        c = self._cfg
        return bool(c.postmark_server_token and c.mail_from)

    def due(self) -> bool:
        return self._clock() >= self._next_at

    def run(self) -> None:   # blocking: via asyncio.to_thread
        now = self._clock()
        try:
            conn = open_rw(self._cfg.db_path)
            try:
                self._run(conn, now)
            finally:
                conn.close()
        except Exception as e:  # noqa: BLE001 - mail must never take the gateway down
            log_exc("campaign-run-failed", e, error=redact(str(e)))
            self._next_at = now + ERROR_BACKOFF

    def _run(self, conn, now: float) -> None:
        stale = store.mark_stale_sending(conn)
        if stale:
            log_warn("campaign-send-unknown", count=stale, reason="interrupted")
        camp = store.active_campaign(conn)
        if camp is None:
            return
        cid, slug = camp["id"], camp["slug"]
        if self._synced_at is None or now - self._synced_at >= SYNC_EVERY:
            try:
                sync_suppressions(self._cfg, conn, cid)
            except MailError as e:      # never mail someone who may have opted out
                log_warn("campaign-sync-failed", campaign=slug, error=redact(str(e)))
                self._next_at = now + ERROR_BACKOFF
                return
            self._synced_at = now
            if self._auto_pause(conn, cid, slug):
                return
        # A ROLLING 24h window, not a UTC day: a calendar-day cap lets a
        # late-evening batch plus a post-midnight one go out back to back.
        window = _utc_str(now - QUOTA_WINDOW)
        sent_24h = store.sent_since(conn, window)
        room = self._cfg.mail_daily_cap - sent_24h
        if room <= 0:
            # one event per campaign per capped stretch — not one per trickle
            # refill as the window slides (that would be ~one a minute)
            last = self._cap_logged
            if last is None or last[0] != slug or now - last[1] > QUOTA_WINDOW / 2:
                self._cap_logged = (slug, now)
                log("campaign-daily-cap", campaign=slug, cap=self._cfg.mail_daily_cap,
                    sent_24h=sent_24h, pending=store.campaign_counts(conn, cid)["pending"])
            oldest = store.oldest_sent_since(conn, window)
            # wake when the oldest send ages out of the window; with nothing in
            # the window the cap itself is <= 0 (a kill switch) — check hourly
            self._next_at = (_parse_utc(oldest) + QUOTA_WINDOW + 60) if oldest else now + 3600
            return

        tally = {"sent": 0, "bounced": 0, "suppressed": 0, "unknown": 0,
                 "retry": 0, "failed": 0}
        error = None
        started = self._monotonic()
        for row in store.next_pending(conn, cid, min(BATCH, room)):
            if self._monotonic() - started > RUN_BUDGET:
                break                                     # rest goes next tick
            email = row["email"]
            url = unsubscribe_url(self._cfg.public_url, row["unsub_token"])
            # before the claim: a rendering bug must not leave the row `sending`
            text, html_body = render(conn, self._cfg.public_url, camp["subject"], camp["body"],
                                     email, url)
            if not store.claim_send(conn, cid, email):
                continue
            try:
                result = send(self._cfg, email, camp["subject"], text,
                              list_unsubscribe_headers(url, self._cfg.mail_reply_to), html_body)
            except MailError as e:
                error = redact(str(e))
                if e.maybe_sent:
                    store.mark_send(conn, cid, email, "unknown", error=error,
                                    at=_utc_str(self._clock()))
                    tally["unknown"] += 1
                elif e.recipient_fault:
                    final = row["attempts"] + 1 >= MAX_ATTEMPTS
                    store.mark_send(conn, cid, email, "failed" if final else "pending",
                                    error=error, attempted=True)
                    tally["failed" if final else "retry"] += 1
                    continue                              # this address only
                else:                                     # account-wide: charge nobody
                    store.mark_send(conn, cid, email, "pending", error=error)
                    tally["retry"] += 1
                self._next_at = now + ERROR_BACKOFF
                break
            status = result["status"]
            store.mark_send(conn, cid, email, status, message_id=result["message_id"],
                            at=_utc_str(self._clock()))
            tally[status] += 1

        if not any(tally.values()):
            self._finish_if_drained(conn, cid, slug)
            return
        counts = store.campaign_counts(conn, cid)
        fields = {"campaign": slug, **tally,
                  "sent_24h": store.sent_since(conn, window),
                  "pending": counts["pending"], "total_sent": counts["sent"],
                  "total_bounced": counts["bounced"]}
        if error:
            log_warn("campaign-batch", **fields, error=error)
        else:
            log("campaign-batch", **fields)

        self._finish_if_drained(conn, cid, slug, counts)

    def _auto_pause(self, conn, cid, slug) -> bool:
        counts = store.campaign_counts(conn, cid)
        attempted = counts["sent"] + counts["bounced"]
        complaints = store.campaign_complaints(conn, cid)
        if (attempted >= BOUNCE_MIN_ATTEMPTS
                and counts["bounced"] / attempted > BOUNCE_MAX_RATE):
            reason = "bounce-rate"
        elif complaints >= COMPLAINT_MIN and complaints / attempted > COMPLAINT_MAX_RATE:
            reason = "complaints"
        else:
            return False
        store.set_campaign_status(conn, cid, "paused")
        log_warn("campaign-auto-paused", campaign=slug, reason=reason,
                 bounced=counts["bounced"], complaints=complaints, attempted=attempted)
        return True

    def _finish_if_drained(self, conn, cid, slug, counts=None) -> None:
        counts = counts or store.campaign_counts(conn, cid)
        if counts["pending"] == 0 and counts["sending"] == 0:
            store.set_campaign_status(conn, cid, "done")
            log("campaign-done", campaign=slug,
                **{k: v for k, v in counts.items() if k not in ("pending", "sending")})
