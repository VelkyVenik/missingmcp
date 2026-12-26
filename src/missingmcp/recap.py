"""The personal "your year in missingmcp" block of a campaign mail.

Built from one account's `tool_usage` counters only (tool name + call count, see the
privacy page) — never from Garmin data, which the gateway doesn't have. Tools map to
eight neutral topics; health-sensitive tools (cycle, pregnancy, ECG, blood pressure,
weight) belong to none of them and must never surface in a mail. The recap goes only
into the mail: don't log it, don't send it to telemetry.
"""
from __future__ import annotations
from collections import Counter
from typing import NamedTuple
from . import store
from .prompts import ASK_FIRST, CAR_CHARGE, CAR_WARM, FAVORITE, TOPICS

# Snapshot of all 14.3k Garmin accounts on 2026-12-26 — refresh before reusing the
# recap: a typical account's share of calls per topic, and the lines in _standing().
TYPICAL_SHARE = {"activities": .407, "recovery": .199, "sleep": .143, "plan": .086,
                 "load": .081, "race": .072, "records": .008, "gear": .005}
_MIN_CALLS = 3          # fewer calls than this say nothing about what someone is into

_NEWCOMER_ORDER = ("sleep", "recovery", "activities", "load", "plan", "race", "records", "gear")
_ORDER = ("plan", "race", "records", "gear", "load", "sleep", "recovery", "activities")

# (next topic, what the person asks about more than average) → (intro, prompt).
# No entry → the topic's own lede and first prompt.
_ADVICE = {
    ("plan", "activities"): (
        "You ask about your activities more than average. Now turn them into a plan.",
        "Look at my workouts from the last month and plan my next week so that it follows on from them. " + ASK_FIRST),
    ("plan", "recovery"): (
        "You keep a closer eye on recovery than most. Let it decide how hard you train.",
        TOPICS["plan"].prompts[2][1]),
    ("plan", "load"): (
        "You watch your training load more than most. Let your assistant keep it on track.",
        "Look at my training load from the last 4 weeks and plan next week so that it grows gently. " + ASK_FIRST),
    ("plan", "race"): (
        "You check what you're capable of more than most. Now train for it.",
        "Look at my race predictions, suggest a realistic 10k goal, and plan my first week towards it. " + ASK_FIRST),
    ("plan", "sleep"): (
        "You ask about sleep more than average. Plan your training around it.",
        "Look at how I slept this week and plan 3 workouts for the next one. Keep them easy if I've been sleeping badly. " + ASK_FIRST),
    ("records", "plan"): (
        "You already plan your workouts with your assistant. Give the plan a target.",
        "What are my personal records, and which one could I realistically beat in the next two months? "
        "Suggest how to change my scheduled workouts to get there. Ask me before you change anything."),
    ("records", "activities"): (
        "You ask about your training more than most. But do you know how close you are to a record?",
        "Compare my best runs from the last two months with my personal records. Which record am I closest to beating?"),
    ("records", "recovery"): (
        "You ask about sleep and recovery more than most. See if they show in your records.",
        "List my personal records with their dates. How was I sleeping and recovering in the weeks before the most recent one?"),
    ("records", "race"): (
        "You check your race predictions more than most. Now put them next to your records.",
        TOPICS["records"].prompts[1][1]),
}
_ADVICE["records", "load"] = _ADVICE["records", "activities"]
_ADVICE["records", "sleep"] = _ADVICE["records", "recovery"]


class Recap(NamedTuple):
    topics: Counter          # topic → calls
    calls: int               # all real Garmin tool calls
    has_car: bool


# `campaign.py test --sample`: made-up people, so no real account is needed to preview.
SAMPLES = {
    "beginner": Recap(Counter(activities=9, sleep=5), 16, False),
    "average": Recap(Counter(activities=50, sleep=12, recovery=15, load=6, race=5), 88, False),
    "all": Recap(Counter(dict.fromkeys(TOPICS, 80)), 693, True),
    "none": Recap(Counter(), 0, False),
}


def topics_of(tool: str) -> set[str]:
    out = set()
    if tool.startswith("get_activit"):
        out.add("activities")
    if "sleep" in tool:
        out.add("sleep")
    if tool == "get_rhr_day" or any(k in tool for k in ("hrv", "readiness", "body_battery", "recovery")):
        out.add("recovery")
    if tool == "get_training_status" or tool.startswith("get_training_load"):
        out.add("load")
    if tool == "get_race_predictions" or "vo2max" in tool:
        out.add("race")
    if (tool.startswith("create") and tool.endswith("workout")) or tool.startswith(
            ("upload_workout", "schedule_w")):
        out.add("plan")
    if tool in ("get_personal_record", "get_goals"):
        out.add("records")
    if "gear" in tool:
        out.add("gear")
    return out


def load(conn, email: str) -> Recap:
    """`email` is the campaign recipient = the account_key (or a subscriber
    without any account → an empty recap)."""
    topics, calls = Counter(), 0
    for tool, n in conn.execute(
            "SELECT tool, calls FROM tool_usage WHERE adapter='garmin' AND account_key=?", (email,)):
        if tool in store.PROTOCOL_METHODS or "/" in tool:
            continue
        calls += n
        for t in topics_of(tool):
            topics[t] += n
    car = conn.execute("SELECT 1 FROM accounts WHERE adapter='car' AND account_key=?", (email,)).fetchone()
    return Recap(topics, calls, car is not None)


def next_topic(topics) -> str | None:
    order = _NEWCOMER_ORDER if len(topics) <= 3 else _ORDER
    return next((t for t in order if t not in topics), None)


def leading_topic(topics: Counter) -> str | None:
    """What this person asks about more than a typical account does. (The plain
    most-called topic would be `activities` for nearly everyone.)"""
    total = sum(topics.values())
    over = {t: n / total / TYPICAL_SHARE[t] for t, n in topics.items() if n >= _MIN_CALLS}
    return max(over, key=over.get) if over else None


def advice(topic: str, lead: str | None) -> tuple[str, str]:
    default = (TOPICS[topic].lede, TOPICS[topic].prompts[0][1])
    return _ADVICE.get((topic, lead), default)


def _standing(n: int) -> tuple[str, str]:
    if n <= 3:
        return "Warming up", "so the best part is still ahead."
    return {4: ("Finding your pace", "so you're halfway there."),
            5: ("Finding your pace", "and half of everyone is at 5 or 6. One more puts you a step ahead."),
            6: ("Strong finish", "and that's further than half of everyone."),
            7: ("Strong finish", "and that's further than 8 in 10 people."),
            8: ("Full distance", "and only 4 in 100 people got this far.")}[n]


class Card(NamedTuple):
    title: str
    line: str
    done: int
    rows: list[tuple[bool, str]]     # (explored, label), explored first
    has_car: bool
    calls: int


def card(r: Recap) -> Card | None:
    """None when there is nothing to show: no Garmin use yet."""
    n = len(r.topics)
    if not n:
        return None
    title, rest = _standing(n)
    rows = [(k in r.topics, t.label) for k, t in TOPICS.items()]
    return Card(title, f"You've explored {n} of {len(TOPICS)} topics, {rest}", n,
                sorted(rows, key=lambda x: not x[0]), r.has_car, r.calls)


def after_card(r: Recap, base: str, utm: str) -> str:
    """Everything below the card, in the campaign markup (mailtext.py)."""
    page = f"{base}/prompts?utm_source={utm}"
    out = []
    topic = next_topic(r.topics)
    if not r.topics:
        out += ["## 👉 Not sure what to ask?", "Copy this into your assistant:",
                f"> {TOPICS['sleep'].prompts[0][1]}",
                f"There's more to copy, for every topic, on the [new prompts page]({page})."]
    elif topic:
        intro, prompt = advice(topic, leading_topic(r.topics))
        label = TOPICS[topic].label
        out += [f"## 👉 Try next: {label[0].lower()}{label[1:]}", f"{intro} Copy this into your assistant:",
                f"> {prompt}", f"There's more like this on the [new prompts page]({page}#{topic})."]
    else:
        out += ["## 💡 Nothing left to discover? Almost.",
                "You know missingmcp better than nearly anyone. So tell me: what's the best thing you've "
                f"asked it? Just reply. With your OK, I'll add it to the [prompts page]({page}) for everyone."]
    if r.topics:
        out += ["And here's my own favorite, good for any day:", f"> {FAVORITE}"]
    if r.has_car:
        out += ["## 🚗 Bonus unlocked: your car",
                "You're one of the first to connect a car. With a Škoda, try this as a scheduled task on cold mornings:",
                f"> {CAR_WARM}"]
    else:
        out += ["## 🚗 Bonus round: your car",
                f"Drive a Škoda or a BMW? Unlock the bonus with the new [beta car connector]({base}/car?utm_source={utm}). "
                "This is how I'd use it, as a scheduled task:",
                f"> {CAR_CHARGE}", "With a Škoda, it can also warm up the car on cold mornings."]
    if r.topics:
        out.append("How do I know this? For each account, I only count which kind of data gets requested, and "
                   "how often. Your questions and your health data aren't stored.")
    return "\n\n".join(out)
