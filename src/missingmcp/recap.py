"""The personal "your year in missingmcp" block of a campaign mail.

Built from one account's `tool_usage` counters only (tool name + call count, see the
privacy page) — never from Garmin data, which the gateway doesn't have. Tools map to
eight neutral topics; health-sensitive tools (cycle, pregnancy, ECG, blood pressure,
weight) belong to none of them and must never surface in a mail. The recap goes only
into the mail: don't log it, don't send it to telemetry.
"""
from __future__ import annotations
from collections import Counter
from datetime import datetime
from typing import NamedTuple
from . import store
from .prompts import ASK_FIRST, CAR_CHARGE, CAR_WARM, FAVORITE, TOPICS

# Snapshot of all 14.3k Garmin accounts on 2026-12-26 — refresh before reusing the
# recap: a typical account's share of calls per topic, and the lines in _standing().
TYPICAL_SHARE = {"activities": .407, "recovery": .199, "sleep": .143, "plan": .086,
                 "load": .081, "race": .072, "records": .008, "gear": .005}
# Same snapshot: (top N %, requests it takes). The lower half gets no badge — a mail
# should not tell anyone they are near the bottom.
RANKS = ((1, 4510), (5, 1566), (10, 876), (20, 421), (30, 242), (40, 158), (50, 103))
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


# WHOOP has its own four topics: label, then the prompt suggested while it's unexplored.
WHOOP_TOPICS = {
    "recovery": ("Recovery", "Look at my recovery from the last two weeks. What do my best mornings have in common?"),
    "sleep": ("Sleep", TOPICS["sleep"].prompts[0][1]),
    "strain": ("Strain", "Compare my daily strain with my recovery the next morning. How much is too much for me?"),
    "workouts": ("Workouts", "Look at my workouts from the last month. Which ones cost me the most recovery?"),
}
_WHOOP_TOOLS = {"get_recover": "recovery", "get_sleep": "sleep", "get_cycle": "strain", "get_workout": "workouts"}
FIRST_QUESTION = "How did I sleep last night, and what does it mean for my training today?"


class Recap(NamedTuple):
    topics: Counter = Counter()      # Garmin topic → calls
    calls: int = 0                   # all real Garmin tool calls
    has_car: bool = False
    since: dict[str, str] = {}       # connected adapter → its connection date, "14 November"
    whoop: frozenset[str] = frozenset()   # explored WHOOP_TOPICS
    whoop_calls: int = 0
    car_calls: int = 0
    signed_up: str | None = None     # newsletter sign-up date

    @property
    def kind(self) -> str:
        """Which card this person gets. Garmin use wins, then any other use."""
        if self.calls:
            return "garmin"
        if self.whoop_calls:
            return "whoop"
        if self.car_calls or (self.has_car and "garmin" not in self.since):
            return "car"
        return "new" if self.since else "subscriber"


# `campaign.py test --sample`: made-up people, so no real account is needed to preview.
SAMPLES = {
    "beginner": Recap(Counter(activities=9, sleep=5), 16, since={"garmin": "2 December"}),
    "average": Recap(Counter(activities=50, sleep=12, recovery=15, load=6, race=5), 88,
                     since={"garmin": "18 October"}),
    "all": Recap(Counter(dict.fromkeys(TOPICS, 80)), 693, True, {"garmin": "9 August", "car": "20 December"}),
    "new": Recap(since={"garmin": "14 November"}),
    "whoop": Recap(since={"whoop": "3 November"}, whoop=frozenset(WHOOP_TOPICS), whoop_calls=116),
    "car": Recap(has_car=True, since={"car": "20 December"}, car_calls=12),
    "subscriber": Recap(signed_up="12 September"),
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


def _day(created_at: str) -> str:
    d = datetime.strptime(created_at[:10], "%Y-%m-%d")
    return f"{d.day} {d:%B}"


def load(conn, email: str) -> Recap:
    """`email` is the campaign recipient: the account_key, or a subscriber's address."""
    topics, whoop, calls = Counter(), set(), Counter()
    for adapter, tool, n in conn.execute(
            "SELECT adapter, tool, calls FROM tool_usage WHERE account_key=?", (email,)):
        if tool in store.PROTOCOL_METHODS or "/" in tool:
            continue
        calls[adapter] += n
        if adapter == "garmin":
            for t in topics_of(tool):
                topics[t] += n
        elif adapter == "whoop":
            whoop |= {t for prefix, t in _WHOOP_TOOLS.items() if tool.startswith(prefix)}
    since = {a: _day(at) for a, at in conn.execute(
        "SELECT adapter, created_at FROM accounts WHERE account_key=?", (email,))}
    signed = conn.execute("SELECT created_at FROM subscribers WHERE email=?", (email,)).fetchone()
    return Recap(topics, calls["garmin"], "car" in since, since, frozenset(whoop),
                 calls["whoop"], calls["car"], _day(signed[0]) if signed else None)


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
    intro: str                       # the sentence above the card
    title: str
    line: str
    rows: list[tuple[bool, str]]     # (explored, label), explored first
    has_car: bool
    calls: int                       # 0 → the line is left out
    badge: str | None = None         # "Top 10% by requests"

    @property
    def done(self) -> int:
        return sum(d for d, _ in self.rows)


def badge(calls: int) -> str | None:
    return next((f"Top {pct}% by requests" for pct, least in RANKS if calls >= least), None)


def card(r: Recap) -> Card:
    part, here = "Here's your part of it:", "And this is where you are:"
    garmin = sorted(((k in r.topics, t.label) for k, t in TOPICS.items()), key=lambda x: not x[0])
    kind, n = r.kind, len(r.topics)
    if kind == "garmin" and n:
        title, rest = _standing(n)
        return Card(part, title, f"You've explored {n} of {len(TOPICS)} topics, {rest}", garmin, r.has_car, r.calls,
                    badge(r.calls))
    if kind == "garmin":             # used, but only tools outside the topics
        return Card(part, "Warming up", f"You've only just started: all {len(TOPICS)} topics are still ahead of you.",
                    garmin, r.has_car, r.calls, badge(r.calls))
    if kind == "whoop":
        rows = sorted(((k in r.whoop, label) for k, (label, _) in WHOOP_TOPICS.items()), key=lambda x: not x[0])
        done, on = len(r.whoop), f"You connected WHOOP on {r.since['whoop']}" if "whoop" in r.since else "You use WHOOP"
        return Card(part, "In the green" if done == len(rows) else "Warming up",
                    f"{on}, and you hold one of only 100 WHOOP spots. You've explored {done} of {len(rows)} topics.",
                    rows, r.has_car, r.whoop_calls)
    if kind == "car":
        return Card(part, "Early driver", "You're one of the first people here to connect a car.",
                    [], True, r.car_calls)
    if kind == "new":
        name = "Garmin" if "garmin" in r.since else "WHOOP"
        on = r.since.get("garmin") or r.since.get("whoop")
        return Card(here, "On the start line", f"You connected {name} on {on}, but your assistant hasn't asked it "
                    "anything yet. One question gets you going.",
                    garmin if name == "Garmin" else [(False, label) for label, _ in WHOOP_TOPICS.values()], r.has_car, 0)
    on = f"You signed up for news on {r.signed_up}" if r.signed_up else "You signed up for news"
    return Card(here, "Before the start", f"{on}, but you haven't connected anything yet. It takes about two minutes.",
                garmin, False, 0)


_COPY = "Copy this into your assistant:"


def _next_step(r: Recap, base: str, utm: str) -> list[str]:
    page, kind = f"{base}/prompts?utm_source={utm}", r.kind
    favorite = ["And here's my own favorite, good for any day:", f"> {FAVORITE}"]
    if kind == "subscriber":
        return ["## 👉 Your first step: connect",
                f"Pick your assistant: [Claude]({base}/garmin?utm_source={utm}), [ChatGPT]({base}/garmin/chatgpt?utm_source={utm}) "
                f"or [Grok]({base}/garmin/grok?utm_source={utm}). Then ask it this:", f"> {FIRST_QUESTION}"]
    if kind == "new":
        return ["## 👉 Your first question", _COPY, f"> {FIRST_QUESTION}",
                "No answer? Check that the connector is turned on in your conversation. If something else got in the "
                "way, reply and tell me what happened. I'll help you get it working.", *favorite,
                f"There's more to copy on the [new prompts page]({page})."]
    if kind == "whoop":
        missing = next((k for k in WHOOP_TOPICS if k not in r.whoop), None)
        head = f"Try next: {WHOOP_TOPICS[missing][0].lower()}" if missing else "Try next: strain against recovery"
        return [f"## 👉 {head}", _COPY, f"> {WHOOP_TOPICS[missing or 'strain'][1]}", *favorite,
                f"There's more to copy on the [new prompts page]({page}). It's written for Garmin, but the sleep and "
                "recovery ones work with WHOOP too."]
    if kind == "car":
        return []
    topic = next_topic(r.topics)
    if topic is None:
        return ["## 💡 Nothing left to discover? Almost.",
                "You know missingmcp better than nearly anyone. So tell me: what's the best thing you've "
                f"asked it? Just reply. With your OK, I'll add it to the [prompts page]({page}) for everyone.", *favorite]
    intro, prompt = advice(topic, leading_topic(r.topics))
    label = TOPICS[topic].label
    return [f"## 👉 Try next: {label[0].lower()}{label[1:]}", f"{intro} {_COPY}", f"> {prompt}",
            f"There's more like this on the [new prompts page]({page}#{topic}).", *favorite]


def after_card(r: Recap, base: str, utm: str) -> str:
    """Everything below the card, in the campaign markup (mailtext.py)."""
    out = _next_step(r, base, utm)
    if r.has_car:
        out += ["## 🚗 Bonus unlocked: your car",
                ("" if r.kind == "car" else "You're one of the first to connect a car. ")
                + "With a Škoda, try this as a scheduled task on cold mornings:",
                f"> {CAR_WARM}"]
        if r.kind == "car":
            out += ["And this one works with a BMW too:", f"> {CAR_CHARGE}",
                    f"Do you have a Garmin watch? It works the same way: [connect it here]({base}/garmin?utm_source={utm})."]
    else:
        out += ["## 🚗 Bonus round: your car",
                f"Drive a Škoda or a BMW? Unlock the bonus with the new [beta car connector]({base}/car?utm_source={utm}). "
                "This is how I'd use it, as a scheduled task:",
                f"> {CAR_CHARGE}", "With a Škoda, it can also warm up the car on cold mornings."]
    if r.kind in ("garmin", "whoop", "car"):
        out.append("How do I know this? For each account, I only count which kind of data gets requested, and "
                   "how often. Your questions and your health data aren't stored.")
    elif r.kind == "new":
        out.append("How do I know this? I can see when an account was connected and whether it's been used. "
                   "Your questions and your health data aren't stored.")
    return "\n\n".join(out)
