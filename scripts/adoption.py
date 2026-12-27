#!/usr/bin/env python3
"""Did a mail campaign make people use more of the connector?

  python scripts/adoption.py <slug>            # ~30 days after the last mail
  python scripts/adoption.py <slug> --days 7   # an early look

Compares the days after each person's own mail with what they had used before it
(`tool_usage.first_used`). Prints totals only and never writes. Everyone gets the
campaign, so there is no control group and the numbers include the season. Two hints
that it was the mail: the same count for the period before it (once first_used goes back
that far), and the per-topic table — people who were recommended a topic vs. others who
hadn't used it either.

On hydra (/opt/missingmcp): docker compose exec gateway python3 /app/scripts/adoption.py <slug>
"""
from __future__ import annotations
import argparse
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from missingmcp import recap, store  # noqa: E402

_FMT = "%Y-%m-%d %H:%M:%S"


def load(conn, slug: str):
    """Garmin accounts the campaign was sent to: email → sent_at, email → [(tool,
    first_used or "")], email → active days."""
    sent = {e: datetime.strptime(at, _FMT) for e, at in conn.execute(
        "SELECT s.email, s.sent_at FROM campaign_sends s JOIN campaigns c ON c.id = s.campaign_id "
        "JOIN accounts a ON a.account_key = s.email AND a.adapter = 'garmin' "
        "WHERE c.slug=? AND s.status='sent'", (slug,))}
    tools, days = defaultdict(list), defaultdict(list)
    for key, tool, first in conn.execute(
            "SELECT account_key, tool, COALESCE(first_used, '') FROM tool_usage WHERE adapter='garmin'"):
        if key in sent and tool not in store.PROTOCOL_METHODS and "/" not in tool:
            tools[key].append((tool, first))
    for key, day in conn.execute("SELECT account_key, day FROM daily_activity WHERE adapter='garmin'"):
        if key in sent:
            days[key].append(day)
    return sent, tools, days


def _pct(hits: list[bool]) -> str:
    return f"{sum(hits)} of {len(hits)} ({100 * sum(hits) / len(hits):.1f}%)" if hits else "0 of 0"


def adopted(starts: dict[str, datetime], tools, window: timedelta) -> dict:
    """What each person first used within `window` of their own start."""
    out = {"new topic": [], "recommended topic": [], "first question ever": [], "new tools": []}
    recommended, others = defaultdict(list), defaultdict(list)   # topic → [taken up?]
    for email, start in starts.items():
        a, b = start.strftime(_FMT), (start + window).strftime(_FMT)
        before = {t for t, first in tools[email] if first < a}   # "" = before it was recorded
        new = {t for t, first in tools[email] if a <= first < b}
        if not before:
            out["first question ever"].append(bool(new))
            continue
        had = {x for t in before for x in recap.topics_of(t)}
        got = {x for t in new for x in recap.topics_of(t)} - had
        nxt = recap.next_topic(had)
        out["new tools"].append(len(new))
        out["new topic"].append(bool(got))
        if nxt:
            out["recommended topic"].append(nxt in got)
        for t in recap.TOPICS:
            if t not in had:
                (recommended if t == nxt else others)[t].append(t in got)
    return out | {"recommended": recommended, "others": others}


def report(conn, slug: str, days: int, now: datetime) -> list[str]:
    sent, tools, active = load(conn, slug)
    window = timedelta(days=days)
    done = {e: at for e, at in sent.items() if at + window <= now}
    out = [f"Garmin accounts mailed: {len(sent)}, of them {days}+ days ago: {len(done)}"]
    if not done:
        return out + ["too early to tell"]
    since = conn.execute("SELECT MIN(first_used) FROM tool_usage").fetchone()[0]
    earlier = {e: at - window for e, at in done.items()}
    periods = [(f"{days} days after the mail", adopted(done, tools, window))]
    if since and since <= min(earlier.values()).strftime(_FMT):
        periods.append((f"{days} days before it", adopted(earlier, tools, window)))
    for name, r in periods:
        n = r["new tools"]
        out += ["", f"{name}:"] + [f"  {k}: {_pct(r[k])}" for k in
                                   ("new topic", "recommended topic", "first question ever")]
        out.append(f"  new tools per person: {sum(n) / len(n) if n else 0:.2f}")

    def per_person(shift):   # whole days; the day of the mail itself is left out
        lo_hi = {e: tuple((at + timedelta(days=d)).strftime("%Y-%m-%d") for d in shift) for e, at in done.items()}
        return sum(lo <= d <= hi for e, (lo, hi) in lo_hi.items() for d in active[e]) / len(done)
    # one day short of the window, so that every counted day is over
    n = days - 1
    if n:
        out += ["", f"active days in {n} days: {per_person((-n, -1)):.1f} before → {per_person((1, n)):.1f} after"]
    r = periods[0][1]
    return out + ["", "topic taken up: when recommended | when missing but not recommended"] + [
        f"  {t}: {_pct(r['recommended'][t])} | {_pct(r['others'][t])}" for t in recap.TOPICS]


def main(argv=None):
    p = argparse.ArgumentParser(description="Tool adoption after a mail campaign (totals only).")
    p.add_argument("slug")
    p.add_argument("--days", type=int, default=30, help="days to look at after each mail")
    p.add_argument("--db", default=None, help="SQLite DB path")
    args = p.parse_args(argv)
    if args.days < 1:
        p.error("--days must be at least 1")
    db = Path(args.db or os.environ.get("DB_PATH") or os.path.join(os.environ.get("DATA_DIR", "/data"), "gateway.db"))
    if not db.exists():
        sys.exit(f"DB not found: {db}\nSet --db, DB_PATH or DATA_DIR.")
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        if not conn.execute("SELECT 1 FROM campaigns WHERE slug=?", (args.slug,)).fetchone():
            sys.exit(f"no campaign {args.slug!r}")
        print("\n".join(report(conn, args.slug, args.days, datetime.now(timezone.utc).replace(tzinfo=None))))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
