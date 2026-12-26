#!/usr/bin/env python3
"""Did a mail campaign make people use more of the connector?

`tool_usage` only keeps running totals, so the state before the campaign has to be
saved right before it starts:

  python scripts/adoption.py snapshot <slug>   # before `campaign.py start <slug>`
  python scripts/adoption.py compare <slug>    # ~30 days after the last mail

The snapshot is $DATA_DIR/snapshots/<slug>.db: per account a hash of the email, topic
counters, number of tools and active days. Delete it once the campaign is evaluated.
`compare` prints totals only, for accounts the campaign was really sent to. There is no
control group, so before/after also contains the season; the per-topic table (people who
were recommended a topic vs. others who hadn't used it either) is the better hint.

The gateway's DB is only ever read. Its path resolves like campaign.py's.
On hydra (/opt/missingmcp): docker compose exec gateway python3 /app/scripts/adoption.py ...
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from missingmcp import recap, store  # noqa: E402

WINDOW = 30   # days of activity compared before/after


def _hash(email: str) -> str:
    return hashlib.sha256(email.encode()).hexdigest()


def _read_only(path) -> sqlite3.Connection:
    return sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)


def state(conn) -> dict[str, dict]:
    """Garmin accounts: hashed email → topics {topic: calls}, tools, calls, days."""
    out = {_hash(k): {"topics": Counter(), "tools": 0, "calls": 0, "days": 0} for (k,) in
           conn.execute("SELECT account_key FROM accounts WHERE adapter='garmin'")}
    for key, tool, n in conn.execute(
            "SELECT account_key, tool, calls FROM tool_usage WHERE adapter='garmin'"):
        a = out.get(_hash(key))
        if a is None or tool in store.PROTOCOL_METHODS or "/" in tool:
            continue
        a["tools"] += 1
        a["calls"] += n
        for t in recap.topics_of(tool):
            a["topics"][t] += n
    for key, days in conn.execute(   # whole days only: today isn't over yet
            "SELECT account_key, COUNT(*) FROM daily_activity WHERE adapter='garmin' "
            "AND day >= date('now', ?) AND day < date('now') GROUP BY account_key", (f"-{WINDOW} days",)):
        if (a := out.get(_hash(key))) is not None:
            a["days"] = days
    return out


def save(accounts: dict[str, dict], path: Path) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))   # never overwrite
    conn = sqlite3.connect(path)
    with conn:
        conn.execute("CREATE TABLE meta (taken_at TEXT NOT NULL)")
        conn.execute("INSERT INTO meta VALUES (?)", (datetime.now(timezone.utc).isoformat(timespec="seconds"),))
        conn.execute("CREATE TABLE accounts (account TEXT PRIMARY KEY, topics TEXT, tools INT, calls INT, days INT)")
        conn.executemany("INSERT INTO accounts VALUES (?, ?, ?, ?, ?)",
                         [(k, json.dumps(a["topics"]), a["tools"], a["calls"], a["days"])
                          for k, a in accounts.items()])
    conn.close()


def read(path: Path) -> tuple[str, dict[str, dict]]:
    conn = _read_only(path)
    taken = conn.execute("SELECT taken_at FROM meta").fetchone()[0]
    accounts = {k: {"topics": Counter(json.loads(t)), "tools": tools, "calls": calls, "days": days}
                for k, t, tools, calls, days in conn.execute("SELECT * FROM accounts")}
    conn.close()
    return taken, accounts


def _pct(n: int, of: int) -> str:
    return f"{n} of {of} ({100 * n / of:.1f}%)" if of else "0 of 0"


def report(before: dict[str, dict], after: dict[str, dict], mailed: set[str]) -> list[str]:
    both = [(before[k], after[k]) for k in sorted(mailed) if k in before and k in after]
    used = [(b, a) for b, a in both if b["calls"]]
    asleep = [(b, a) for b, a in both if not b["calls"]]
    recommended, others = defaultdict(list), defaultdict(list)   # topic → [took it up?]
    for b, a in used:
        if not b["topics"]:
            continue   # only used tools outside the topics
        nxt = recap.next_topic(b["topics"])
        for t in recap.TOPICS:
            if t not in b["topics"]:
                (recommended if t == nxt else others)[t].append(t in a["topics"])
    hits = [x for xs in recommended.values() for x in xs]

    def mean(field, i):
        return sum(p[i][field] for p in used) / len(used) if used else 0
    out = [f"mailed Garmin accounts in both states: {len(both)}",
           f"picked up a new topic: {_pct(sum(len(a['topics']) > len(b['topics']) for b, a in used), len(used))}",
           f"took up the recommended topic: {_pct(sum(hits), len(hits))}",
           f"asked for the first time ever: {_pct(sum(a['calls'] > 0 for _, a in asleep), len(asleep))}",
           f"tools used per person: {mean('tools', 0):.1f} → {mean('tools', 1):.1f}",
           f"active days in {WINDOW} days: {mean('days', 0):.1f} → {mean('days', 1):.1f}",
           "", "topic: taken up when recommended | when missing but not recommended"]
    return out + [f"  {t}: {_pct(sum(recommended[t]), len(recommended[t]))} | "
                  f"{_pct(sum(others[t]), len(others[t]))}" for t in recap.TOPICS]


def main(argv=None):
    p = argparse.ArgumentParser(description="Tool adoption before/after a mail campaign.")
    p.add_argument("cmd", choices=("snapshot", "compare"))
    p.add_argument("slug")
    p.add_argument("--db", default=None, help="SQLite DB path")
    args = p.parse_args(argv)
    if Path(args.slug).name != args.slug:
        sys.exit("slug must be a plain name")
    db = Path(args.db or os.environ.get("DB_PATH") or os.path.join(os.environ.get("DATA_DIR", "/data"), "gateway.db"))
    if not db.exists():
        sys.exit(f"DB not found: {db}\nSet --db, DB_PATH or DATA_DIR.")
    path = db.parent / "snapshots" / f"{args.slug}.db"
    conn = _read_only(db)
    try:
        if args.cmd == "snapshot":
            if path.exists():
                sys.exit(f"{path} already exists")
            now = state(conn)
            save(now, path)
            print(f"saved {len(now)} accounts to {path}")
            return
        if not path.exists():
            sys.exit(f"no snapshot {path}")
        mailed = {_hash(e) for (e,) in conn.execute(
            "SELECT s.email FROM campaign_sends s JOIN campaigns c ON c.id = s.campaign_id "
            "WHERE c.slug=? AND s.status='sent'", (args.slug,))}
        taken, before = read(path)
        print(f"snapshot from {taken}")
        print("\n".join(report(before, state(conn), mailed)))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
