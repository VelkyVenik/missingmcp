"""The personal recap block and the rich campaign markup (text + HTML parts)."""
import importlib.util
import re
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path

import pytest

from missingmcp import mailer, mailtext, recap, store
from missingmcp.prompts import TOPICS

SECRET = "k" * 40
BASE = "https://gw.example.com"
ROOT = Path(__file__).parent.parent
RICH = "Format: rich\n\nHi,\n\n{{recap:news}}\n\n## What's new\n\n**Bold.** See [guide](https://x.com/a?b=1)."


def _conn(tmp_path, tools=(), email="a@x.com", adapter="garmin"):
    conn = store.init_db(str(tmp_path / "gateway.db"))
    store.upsert_account(conn, adapter, email, "{}", SECRET)
    for tool, calls in tools:
        conn.execute("INSERT INTO tool_usage (adapter, account_key, tool, calls, last_used) VALUES (?, ?, ?, ?, '2026-12-01 10:00:00')",
                     (adapter, email, tool, calls))
    conn.commit()
    return conn


def _render(conn, email="a@x.com", person=None, body=RICH):
    return mailer.render(conn, BASE, "Subj", body, email, person)


def test_load_counts_real_tools_of_that_account_only(tmp_path):
    conn = _conn(tmp_path, [("get_sleep_data", 4), ("get_activities", 6), ("tools/list", 50),
                            ("initialize", 9), ("server/discover", 9), ("get_stats", 2)])
    conn.execute("INSERT INTO tool_usage (adapter, account_key, tool, calls, last_used) VALUES ('garmin','b@x.com','get_gear',7,'2026-12-01')")
    r = recap.load(conn, "a@x.com")
    assert r.topics == Counter(activities=6, sleep=4)
    assert r.calls == 12 and r.has_car is False
    assert recap.load(conn, "nobody@x.com") == recap.Recap()


def test_everyone_gets_a_card_about_them(tmp_path):
    conn = _conn(tmp_path)                                   # a@: garmin, never asked anything
    store.upsert_account(conn, "whoop", "w@x.com", "{}", SECRET)
    store.upsert_account(conn, "car", "c@x.com", "{}", SECRET)
    store.add_subscriber(conn, "s@x.com")
    conn.execute("UPDATE accounts SET created_at='2026-11-04 09:00:00'")
    conn.execute("UPDATE subscribers SET created_at='2026-09-12 09:00:00'")
    conn.execute("INSERT INTO tool_usage (adapter, account_key, tool, calls, last_used) VALUES ('whoop','w@x.com','get_recoveries',3,'2026-12-01')")
    conn.execute("INSERT INTO tool_usage (adapter, account_key, tool, calls, last_used) VALUES ('garmin','a@x.com','tools/list',3,'2026-12-01')")
    conn.commit()
    for email, kind, line in (("a@x.com", "new", "You connected Garmin on 4 November, but"),
                              ("w@x.com", "whoop", "You connected WHOOP on 4 November, and"),
                              ("c@x.com", "car", "one of the first people"),
                              ("s@x.com", "subscriber", "You signed up for news on 12 September")):
        r = recap.load(conn, email)
        assert r.kind == kind
        text, page = _render(conn, email)
        assert line in text and line in page
    assert recap.card(recap.load(conn, "w@x.com")).done == 1


@pytest.mark.parametrize("calls, expected", [
    (144631, "Top 1% by requests"), (876, "Top 10% by requests"), (875, "Top 20% by requests"),
    (103, "Top 50% by requests"), (102, None), (1, None)])
def test_badge_only_for_the_upper_half(tmp_path, calls, expected):
    assert recap.badge(calls) == expected
    text, page = _render(_conn(tmp_path, [("get_sleep_data", calls)]))
    for part in (text, page):
        assert ("by requests" in part) is (expected is not None)
        assert expected is None or expected in part


def test_only_tools_outside_the_topics(tmp_path):
    conn = _conn(tmp_path, [("get_stats", 4)])
    text, _ = _render(conn)
    assert "all 8 topics are still ahead" in text and "4 times" in text


def test_sensitive_tools_belong_to_no_topic():
    for tool in ("get_menstrual_calendar_data", "get_pregnancy_summary", "get_ecg_recordings",
                 "get_blood_pressure", "get_weigh_ins", "get_body_composition"):
        assert recap.topics_of(tool) == set()


def test_topic_keys_agree():
    keys = set(TOPICS)
    assert keys == set(recap._ORDER) == set(recap._NEWCOMER_ORDER) == set(recap.TYPICAL_SHARE)
    assert {k for pair in recap._ADVICE for k in pair} <= keys


@pytest.mark.parametrize("have, expected", [
    ({"activities"}, "sleep"),                              # newcomer: an easy one first
    ({"activities", "sleep", "recovery", "load"}, "plan"),  # settled in: planning
    (set(TOPICS) - {"records", "gear"}, "records"),
    (set(TOPICS), None)])
def test_next_topic(have, expected):
    assert recap.next_topic(have) == expected


def test_leading_topic_is_relative_to_a_typical_account():
    # activities is called most, but sleep is what stands out
    assert recap.leading_topic(Counter(activities=50, sleep=40)) == "sleep"
    assert recap.leading_topic(Counter(gear=1)) is None     # too few calls to say anything
    assert recap.advice("plan", "sleep")[0].startswith("You ask about sleep")
    assert recap.advice("gear", "sleep") == (TOPICS["gear"].lede, TOPICS["gear"].prompts[0][1])


@pytest.mark.parametrize("n", range(1, 9))
def test_card_for_every_count(n):
    c = recap.card(recap.Recap(Counter(dict.fromkeys(list(TOPICS)[:n], 5)), 1, False))
    assert c.done == n and f"{n} of 8 topics" in c.line
    assert [done for done, _ in c.rows] == [True] * n + [False] * (8 - n)


class _Balanced(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []

    def handle_starttag(self, tag, attrs):
        if tag not in ("meta", "br"):
            self.stack.append(tag)

    def handle_endtag(self, tag):
        assert self.stack.pop() == tag


@pytest.mark.parametrize("sample", list(recap.SAMPLES))
def test_real_campaign_renders_for_every_kind_of_person(tmp_path, sample):
    spec = importlib.util.spec_from_file_location("campaign", ROOT / "scripts" / "campaign.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _, body = mod.load_text("2027-01-year-in-review")
    text, page = _render(_conn(tmp_path), person=recap.SAMPLES[sample], body=body)
    p = _Balanced()
    p.feed(page)
    assert p.stack == []
    for part in (text, page):
        assert "{{" not in part.replace(mailer.UNSUBSCRIBE, "") and "**" not in part and "](" not in part and "Format:" not in part
        assert mailer.UNSUBSCRIBE in part
        assert ("asked MissingMCP.com" in part) is (sample not in ("new", "subscriber"))
    assert ("unlocked!" in text) is recap.SAMPLES[sample].has_car
    assert "<img" not in page and "## " not in text


def test_text_and_html_carry_the_same_recap(tmp_path):
    conn = _conn(tmp_path, [("get_activities", 1200), ("get_sleep_data", 1), ("get_hrv_data", 1),
                            ("get_training_status", 1)])
    store.upsert_account(conn, "car", "a@x.com", "{}", SECRET)
    text, page = _render(conn)
    for part in (text, page):
        assert "4 of 8 topics" in part and "1,203 times" in part and "unlocked!" in part
        assert "plan my next week" in part                       # planning, led by activities
        assert f"{BASE}/prompts?utm_source=news#plan" in part
    assert "guide (https://x.com/a?b=1)" in text and '<a href="https://x.com/a?b=1"' in page


def test_plain_campaign_is_untouched(tmp_path):
    text, page = _render(_conn(tmp_path), body="Hi **you** {{recap:x}}")
    assert page is None and text.startswith("Hi **you** {{recap:x}}\n\n--\n")


def test_html_is_escaped(tmp_path):
    _, page = _render(_conn(tmp_path), body="Format: rich\n\na < b <script> & c")
    assert "a &lt; b &lt;script&gt; &amp; c" in page
