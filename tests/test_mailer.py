"""Mail campaigns — audience selection, the send ledger, and the Mailer's
pacing / error handling. The Postmark API is faked at httpx.request; the clock is
injected, so nothing reads the wall clock."""
import json
from datetime import datetime, timezone

import httpx
import pytest

from missingmcp import mailer, store
from missingmcp.config import load_config

SECRET = "k" * 40
# 2026-10-05 10:00 UTC
NOW = datetime(2026, 10, 5, 10, 0, tzinfo=timezone.utc).timestamp()


def _cfg(tmp_path, **env):
    base = {"GATEWAY_SECRET": SECRET, "DATA_DIR": str(tmp_path),
            "DB_PATH": str(tmp_path / "gateway.db"), "PUBLIC_URL": "https://gw.example.com",
            "POSTMARK_SERVER_TOKEN": "tok",
            "MAIL_FROM": "me@news.example.com", "MAIL_FROM_NAME": "Me",
            "MAIL_REPLY_TO": "me@example.com", "MAIL_DAILY_CAP": "180"}
    base.update(env)
    return load_config(base)


def _events(capsys) -> list[dict]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()
            if line.strip().startswith("{")]


class _Resp:
    def __init__(self, status, data):
        self.status_code, self._data = status, data

    def json(self):
        return self._data


def _ok(to):
    return _Resp(200, {"To": to, "MessageID": f"<{to}>", "ErrorCode": 0, "Message": "OK"})


@pytest.fixture
def api(monkeypatch):
    """Records every send; `api.reply` maps a recipient to a response or an
    exception (default: accepted). `api.suppressed` is the stream's list as
    {address: reason}, or an exception; reads are counted in `api.syncs`."""
    class Api:
        def __init__(self):
            self.calls, self.reply, self.suppressed, self.syncs = [], {}, {}, 0

        def request(self, method, url, json=None, headers=None, timeout=None):
            if method == "GET":
                assert url.endswith("/message-streams/broadcast/suppressions/dump")
                self.syncs += 1
                if isinstance(self.suppressed, Exception):
                    raise self.suppressed
                return _Resp(200, {"Suppressions": [
                    {"EmailAddress": e, "SuppressionReason": r, "Origin": "Recipient"}
                    for e, r in self.suppressed.items()]})
            self.calls.append({"url": url, "json": json, "headers": headers})
            r = self.reply.get(json["To"])
            if isinstance(r, Exception):
                raise r
            return r or _ok(json["To"])
    a = Api()
    monkeypatch.setattr(mailer.httpx, "request", a.request)
    return a


def _db(tmp_path, people=3):
    conn = store.init_db(str(tmp_path / "gateway.db"))
    for i in range(people):
        store.upsert_account(conn, "garmin", f"u{i}@x.com", "{}", SECRET)
    return conn


def _campaign(conn, slug="c1", status="active"):
    cid = store.create_campaign(conn, slug, "Hello", "Body text.", "all",
                                store.campaign_audience(conn, "all"))
    if status != "draft":
        store.set_campaign_status(conn, cid, status)
    return cid


# --- audience ---------------------------------------------------------------

def test_audience_orders_by_activity_and_excludes_unsubscribed(tmp_path):
    conn = _db(tmp_path, people=0)
    for key in ("idle@x.com", "old@x.com", "new@x.com", "gone@x.com"):
        store.upsert_account(conn, "garmin", key, "{}", SECRET)
    store.upsert_account(conn, "whoop", "new@x.com", "{}", SECRET)   # same person, 2 adapters
    store.add_subscriber(conn, "fan@x.com")
    store.add_subscriber(conn, "old@x.com")                          # user AND subscriber
    rows = [("old@x.com", "get_sleep", "2026-09-01 10:00:00"),
            ("new@x.com", "get_sleep", "2026-10-04 10:00:00"),
            # protocol traffic is not activity: idle@ stays "never active"
            ("idle@x.com", "tools/list", "2026-10-05 09:00:00")]
    for key, tool, last in rows:
        conn.execute("INSERT INTO tool_usage VALUES ('garmin', ?, ?, 1, ?)", (key, tool, last))
    conn.commit()
    store.add_unsubscribe(conn, "gone@x.com", "manual")
    store.upsert_account(conn, "car", "driver@x.com", "{}", SECRET)  # car only: never mailed
    store.upsert_account(conn, "car", "new@x.com", "{}", SECRET)

    assert store.campaign_audience(conn, "all") == [
        "new@x.com", "old@x.com", "fan@x.com", "idle@x.com"]
    assert store.campaign_audience(conn, "users") == ["new@x.com", "old@x.com", "idle@x.com"]
    assert store.campaign_audience(conn, "subscribers") == ["old@x.com", "fan@x.com"]


def test_unsubscribe_drops_pending_sends_only(tmp_path):
    conn = _db(tmp_path, people=2)
    cid = _campaign(conn)
    store.mark_send(conn, cid, "u0@x.com", "sent")
    store.add_unsubscribe(conn, "u0@x.com", "link")
    store.add_unsubscribe(conn, "u1@x.com", "link")
    store.add_unsubscribe(conn, "u1@x.com", "link")      # idempotent
    counts = store.campaign_counts(conn, cid)
    assert counts["sent"] == 1 and counts["unsubscribed"] == 1 and counts["pending"] == 0


# --- Mailer -----------------------------------------------------------------

def test_disabled_without_mail_config(tmp_path):
    assert not mailer.Mailer(_cfg(tmp_path, POSTMARK_SERVER_TOKEN="")).enabled
    assert mailer.Mailer(_cfg(tmp_path)).enabled


def test_run_sends_a_batch_with_footer_and_unsubscribe_headers(tmp_path, api, capsys):
    conn = _db(tmp_path, people=2)
    cid = _campaign(conn)
    mailer.Mailer(_cfg(tmp_path), clock=lambda: NOW).run()

    assert [c["json"]["To"] for c in api.calls] == ["u0@x.com", "u1@x.com"]
    call = api.calls[0]
    assert call["url"] == "https://api.postmarkapp.com/email"
    assert call["headers"]["X-Postmark-Server-Token"] == "tok"
    body = call["json"]
    assert body["From"] == '"Me" <me@news.example.com>'
    assert body["ReplyTo"] == "me@example.com"
    assert body["MessageStream"] == "broadcast"
    assert body["TrackOpens"] is False and body["TrackLinks"] == "None"
    token = conn.execute("SELECT unsub_token FROM campaign_sends WHERE email='u0@x.com'").fetchone()[0]
    url = f"https://gw.example.com/unsubscribe?t={token}"
    assert body["TextBody"].startswith("Body text.\n\n--\n") and url in body["TextBody"]
    assert {h["Name"]: h["Value"] for h in body["Headers"]} == {
        "List-Unsubscribe": f"<{url}>, <mailto:me@example.com?subject=unsubscribe>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}

    assert store.campaign_counts(conn, cid)["sent"] == 2
    assert store.get_campaign(conn, "c1")["status"] == "done"
    events = {e["event"]: e for e in _events(capsys)}
    assert events["campaign-batch"]["sent"] == 2
    assert "u0@x.com" not in json.dumps(events)          # never log an address
    assert "campaign-done" in events


def test_inactive_recipient_is_recorded_as_suppressed(tmp_path, api):
    conn = _db(tmp_path, people=2)
    cid = _campaign(conn)
    api.reply = {"u0@x.com": _err(422, "inactive", 406)}
    mailer.Mailer(_cfg(tmp_path), clock=lambda: NOW).run()
    c = store.campaign_counts(conn, cid)
    assert (c["suppressed"], c["sent"]) == (1, 1)
    assert store.sent_since(conn, "2000-01-01 00:00:00") == 1    # nothing went out to u0@


def test_provider_opt_outs_and_complaints_are_never_mailed(tmp_path, api, capsys):
    conn = _db(tmp_path, people=3)
    cid = _campaign(conn)
    api.suppressed = {"U0@x.com": "ManualSuppression", "u1@x.com": "SpamComplaint"}
    mailer.Mailer(_cfg(tmp_path), clock=lambda: NOW).run()
    assert [c["json"]["To"] for c in api.calls] == ["u2@x.com"]
    assert store.campaign_counts(conn, cid)["unsubscribed"] == 2
    assert dict(map(tuple, conn.execute("SELECT email, source FROM unsubscribes"))) == {
        "u0@x.com": "provider", "u1@x.com": "complaint"}
    out = _events(capsys)
    assert next(e for e in out if e["event"] == "campaign-suppressions")["complaint"] == 1
    assert "u1@x.com" not in json.dumps(out)


def test_nothing_is_sent_when_the_suppression_list_cant_be_read(tmp_path, api, capsys):
    conn = _db(tmp_path, people=2)
    cid = _campaign(conn)
    api.suppressed = httpx.ReadTimeout("slow")
    m = mailer.Mailer(_cfg(tmp_path), clock=lambda: NOW)
    m.run()
    assert api.calls == [] and not m.due()
    assert store.campaign_counts(conn, cid)["pending"] == 2
    assert "campaign-sync-failed" in [e["event"] for e in _events(capsys)]


def test_suppression_list_is_read_every_ten_minutes(tmp_path, api):
    _campaign(_db(tmp_path, people=40))
    t = [NOW]
    m = mailer.Mailer(_cfg(tmp_path), clock=lambda: t[0])
    m.run()
    t[0] += 60
    m.run()
    assert api.syncs == 1
    t[0] += mailer.SYNC_EVERY
    m.run()
    assert api.syncs == 2


def test_batch_size_and_daily_cap(tmp_path, api, capsys):
    conn = _db(tmp_path, people=25)
    cid = _campaign(conn)
    m = mailer.Mailer(_cfg(tmp_path, MAIL_DAILY_CAP="12"), clock=lambda: NOW)
    m.run()
    assert len(api.calls) == mailer.BATCH
    m.run()
    assert len(api.calls) == 12                          # capped, not a full 2nd batch
    m.run()                                              # at cap: logs once, sends nothing
    m.run()
    assert len(api.calls) == 12
    assert store.campaign_counts(conn, cid)["pending"] == 13
    caps = [e for e in _events(capsys) if e["event"] == "campaign-daily-cap"]
    assert len(caps) == 1 and caps[0]["pending"] == 13 and caps[0]["sent_24h"] == 12
    # not due again until the oldest send ages out of the 24h window
    assert not m.due()
    m._clock = lambda: NOW + mailer.QUOTA_WINDOW + 61
    assert m.due()


def test_cap_is_a_rolling_24h_window_not_a_utc_day(tmp_path, api, capsys):
    """Regression: 180 sent late evening + a fresh 'day' after UTC midnight
    went out back to back, over the cap."""
    conn = _db(tmp_path, people=30)
    cid = _campaign(conn)
    evening = datetime(2026, 10, 4, 21, 40, tzinfo=timezone.utc).timestamp()
    t = [evening]
    m = mailer.Mailer(_cfg(tmp_path, MAIL_DAILY_CAP="10"), clock=lambda: t[0])
    m.run()
    assert len(api.calls) == 10
    t[0] = datetime(2026, 10, 5, 0, 10, tzinfo=timezone.utc).timestamp()  # past midnight
    m.run()
    assert len(api.calls) == 10                          # still inside the 24h window
    assert m._next_at == evening + mailer.QUOTA_WINDOW + 60
    t[0] = m._next_at
    m.run()
    assert len(api.calls) == 20                          # the evening batch aged out
    assert store.campaign_counts(conn, cid)["pending"] == 10
    caps = [e for e in _events(capsys) if e["event"] == "campaign-daily-cap"]
    assert len(caps) == 1


def _err(status, message, code=10):
    return _Resp(status, {"ErrorCode": code, "Message": message})


def test_recipient_rejection_retries_that_address_only(tmp_path, api, capsys):
    conn = _db(tmp_path, people=3)
    cid = _campaign(conn)
    api.reply = {"u0@x.com": _err(422, "invalid recipient u0@x.com", 300)}
    m = mailer.Mailer(_cfg(tmp_path), clock=lambda: NOW)
    m.run()
    # the bad address doesn't hold up the batch, nor the mailer
    assert [c["json"]["To"] for c in api.calls] == ["u0@x.com", "u1@x.com", "u2@x.com"]
    assert m.due()
    row = conn.execute("SELECT status, attempts FROM campaign_sends "
                       "WHERE email='u0@x.com'").fetchone()
    assert tuple(row) == ("pending", 1)
    m.run()
    m.run()
    assert conn.execute("SELECT status FROM campaign_sends WHERE email='u0@x.com'"
                        ).fetchone()[0] == "failed"
    out = _events(capsys)
    batches = [e for e in out if e["event"] == "campaign-batch"]
    assert batches[0]["level"] == "warn" and batches[-1]["failed"] == 1
    assert "u0@x.com" not in json.dumps(out)              # provider text is redacted
    assert "<email>" in batches[0]["error"]
    assert store.get_campaign(conn, "c1")["status"] == "done"
    assert store.requeue(conn, cid, "failed") == 1
    assert conn.execute("SELECT attempts FROM campaign_sends WHERE email='u0@x.com'"
                        ).fetchone()[0] == 0


@pytest.mark.parametrize("status, code", [(401, 10), (429, 0), (422, 412), (422, 1235)])
def test_account_wide_error_charges_nobody_and_backs_off(tmp_path, api, status, code):
    conn = _db(tmp_path, people=2)
    cid = _campaign(conn)
    api.reply = {"u0@x.com": _err(status, "nope", code)}
    t = [NOW]
    m = mailer.Mailer(_cfg(tmp_path), clock=lambda: t[0])
    for _ in range(5):                                    # a long outage...
        m.run()
        assert not m.due()
        t[0] += mailer.ERROR_BACKOFF
    assert len(api.calls) == 5                            # one probe per backoff
    row = conn.execute("SELECT status, attempts FROM campaign_sends "
                       "WHERE email='u0@x.com'").fetchone()
    assert tuple(row) == ("pending", 0)                   # ...burns no recipient
    assert store.campaign_counts(conn, cid)["failed"] == 0


def test_run_budget_stops_a_slow_batch(tmp_path, api):
    conn = _db(tmp_path, people=5)
    _campaign(conn)
    ticks = iter([0, 0, 10, 20, 31, 40])                  # monotonic seconds per check
    m = mailer.Mailer(_cfg(tmp_path), clock=lambda: NOW, monotonic=lambda: next(ticks))
    m.run()
    assert len(api.calls) == 3                            # 4th check is past RUN_BUDGET


def test_unsubscribe_after_requeue_is_never_mailed(tmp_path, api):
    conn = _db(tmp_path, people=2)
    cid = _campaign(conn)
    store.mark_send(conn, cid, "u0@x.com", "unknown")
    store.mark_send(conn, cid, "u1@x.com", "failed")
    store.add_unsubscribe(conn, "u1@x.com", "link")       # drops failed rows too
    store.requeue(conn, cid, "unknown")
    store.add_unsubscribe(conn, "u0@x.com", "link")       # after the requeue...
    conn.execute("UPDATE campaign_sends SET status='pending' WHERE email='u0@x.com'")
    conn.commit()                                         # ...even if a row slipped back
    mailer.Mailer(_cfg(tmp_path), clock=lambda: NOW).run()
    assert api.calls == []
    assert store.campaign_counts(conn, cid)["unsubscribed"] == 2


def test_recipient_purged_after_the_batch_was_loaded_is_never_mailed(tmp_path, api, monkeypatch):
    conn = _db(tmp_path)
    _campaign(conn)
    load = store.next_pending

    def load_then_purge(*args):
        rows = load(*args)
        conn.execute("DELETE FROM campaign_sends WHERE email='u1@x.com'")
        conn.commit()
        return rows
    monkeypatch.setattr(store, "next_pending", load_then_purge)
    mailer.Mailer(_cfg(tmp_path)).run()
    assert {c["json"]["To"] for c in api.calls} == {"u0@x.com", "u2@x.com"}


def test_unknown_counts_toward_the_daily_cap(tmp_path, api):
    conn = _db(tmp_path, people=4)
    cid = _campaign(conn)
    api.reply = {"u0@x.com": httpx.ReadTimeout("slow")}
    m = mailer.Mailer(_cfg(tmp_path, MAIL_DAILY_CAP="2"), clock=lambda: NOW)
    m.run()
    m._next_at = 0                                        # skip the backoff
    m.run()
    assert len(api.calls) == 2                            # unknown + 1 sent = cap
    assert store.campaign_counts(conn, cid)["pending"] == 2


def test_ambiguous_send_parks_as_unknown_and_is_never_resent(tmp_path, api):
    conn = _db(tmp_path, people=2)
    cid = _campaign(conn)
    api.reply = {"u0@x.com": httpx.ReadTimeout("slow")}
    t = [NOW]
    m = mailer.Mailer(_cfg(tmp_path), clock=lambda: t[0])
    m.run()
    t[0] += mailer.ERROR_BACKOFF
    m.run()
    assert [c["json"]["To"] for c in api.calls] == ["u0@x.com", "u1@x.com"]
    assert store.unknown_sends(conn, cid) == ["u0@x.com"]
    assert store.get_campaign(conn, "c1")["status"] == "done"   # nothing pending
    assert store.requeue(conn, cid, "unknown") == 1


def test_crash_mid_send_becomes_unknown(tmp_path, api, capsys):
    conn = _db(tmp_path, people=1)
    cid = _campaign(conn)
    api.reply = {"u0@x.com": RuntimeError("process died")}
    t = [NOW]
    m = mailer.Mailer(_cfg(tmp_path), clock=lambda: t[0])
    m.run()                                              # never raises
    assert conn.execute("SELECT status FROM campaign_sends").fetchone()[0] == "sending"
    t[0] += mailer.ERROR_BACKOFF
    m.run()
    assert store.unknown_sends(conn, cid) == ["u0@x.com"]
    assert len(api.calls) == 1
    # a crash-interrupted send may have reached the provider: it counts toward the quota
    assert store.sent_since(conn, "2000-01-01 00:00:00") == 1
    names = [e["event"] for e in _events(capsys)]
    assert "campaign-run-failed" in names and "campaign-send-unknown" in names


@pytest.mark.parametrize("reason, few, many, expected", [
    ("HardBounce", 3, 4, "bounce-rate"), ("SpamComplaint", 2, 3, "complaints")])
def test_late_bounces_and_complaints_auto_pause(tmp_path, api, capsys, monkeypatch,
                                                reason, few, many, expected):
    monkeypatch.setattr(mailer, "BATCH", 60)
    conn = _db(tmp_path, people=200)
    cid = _campaign(conn)
    people = store.campaign_audience(conn, "all")
    t = [NOW]
    m = mailer.Mailer(_cfg(tmp_path, MAIL_DAILY_CAP="1000"), clock=lambda: t[0])
    m.run()                                                 # 60 accepted, none judged yet
    api.suppressed = dict.fromkeys(people[:few], reason)
    t[0] += mailer.SYNC_EVERY
    m.run()
    assert store.get_campaign(conn, "c1")["status"] == "active" and len(api.calls) == 120
    api.suppressed = dict.fromkeys(people[:many] if expected == "complaints" else people[:7], reason)
    t[0] += mailer.SYNC_EVERY
    m.run()                                                 # paused before the next batch
    assert store.get_campaign(conn, "c1")["status"] == "paused" and len(api.calls) == 120
    paused = [e for e in _events(capsys) if e["event"] == "campaign-auto-paused"]
    assert [p["reason"] for p in paused] == [expected]
    assert store.campaign_counts(conn, cid)["pending"] == 80


def test_no_active_campaign_is_a_no_op(tmp_path, api):
    conn = _db(tmp_path, people=2)
    _campaign(conn, status="draft")
    mailer.Mailer(_cfg(tmp_path), clock=lambda: NOW).run()
    assert api.calls == []


def test_zero_cap_is_a_quiet_kill_switch(tmp_path, api, capsys):
    conn = _db(tmp_path, people=2)
    _campaign(conn)
    m = mailer.Mailer(_cfg(tmp_path, MAIL_DAILY_CAP="0"), clock=lambda: NOW)
    m.run()
    assert api.calls == [] and m._next_at == NOW + 3600     # hourly, not every tick


def test_cap_event_logged_again_for_a_different_campaign(tmp_path, api, capsys):
    conn = _db(tmp_path, people=4)
    a = _campaign(conn, "a")
    t = [NOW]
    m = mailer.Mailer(_cfg(tmp_path, MAIL_DAILY_CAP="2"), clock=lambda: t[0])
    m.run()
    m.run()                                                 # a: capped → event
    store.set_campaign_status(conn, a, "paused")
    store.create_campaign(conn, "b", "Hi", "Body", "all", ["u0@x.com"])
    store.set_campaign_status(conn, store.get_campaign(conn, "b")["id"], "active")
    t[0] += 3600
    m.run()                                                 # b: capped → its own event
    caps = [e["campaign"] for e in _events(capsys) if e["event"] == "campaign-daily-cap"]
    assert caps == ["a", "b"]


# --- rich campaigns -----------------------------------------------------------

def test_rich_campaign_sends_each_person_their_own_recap(tmp_path, api):
    conn = _db(tmp_path, people=2)
    conn.execute("INSERT INTO tool_usage VALUES ('garmin','u0@x.com','get_sleep_data',7,'2026-10-01 10:00:00')")
    conn.commit()
    cid = store.create_campaign(conn, "r", "Hello", "Format: rich\n\n{{recap:n}}", "all",
                                store.campaign_audience(conn, "all"))
    store.set_campaign_status(conn, cid, "active")
    mailer.Mailer(_cfg(tmp_path), clock=lambda: NOW).run()
    sent = {c["json"]["To"]: c["json"] for c in api.calls}
    assert "7 times" in sent["u0@x.com"]["TextBody"] and "7 times" in sent["u0@x.com"]["HtmlBody"]
    assert "times" not in sent["u1@x.com"]["TextBody"]
    assert store.campaign_counts(conn, cid)["sent"] == 2


def test_plain_campaign_has_no_html_part(tmp_path, api):
    conn = _db(tmp_path, people=1)
    _campaign(conn)
    mailer.Mailer(_cfg(tmp_path), clock=lambda: NOW).run()
    assert "HtmlBody" not in api.calls[0]["json"]


def test_render_failure_leaves_the_recipient_pending(tmp_path, api, monkeypatch):
    conn = _db(tmp_path, people=1)
    cid = _campaign(conn)
    monkeypatch.setattr(mailer, "render", lambda *a, **k: 1 / 0)
    mailer.Mailer(_cfg(tmp_path), clock=lambda: NOW).run()
    assert api.calls == [] and store.campaign_counts(conn, cid)["pending"] == 1
