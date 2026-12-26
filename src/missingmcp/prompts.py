"""Ready-to-copy prompts, by topic: the one source for the /prompts page and for
the "try next" step of the recap mail (recap.py). Plain text here; callers escape."""
from __future__ import annotations
import html
from typing import NamedTuple


class Topic(NamedTuple):
    label: str
    lede: str
    prompts: tuple[tuple[str, str], ...]      # (title, prompt); the first one is the default


FAVORITE = "Look at my numbers and my history, and suggest a workout for today."      # the operator's own
ASK_FIRST = "Show me the plan first, and once I say yes, schedule it in my Garmin calendar."

# The eight Garmin topics, in display order. Keys are the page's anchors.
TOPICS: dict[str, Topic] = {
    "activities": Topic("Activities", "Splits, heart rate zones, weather: ask what's behind the numbers.", (
        ("Compare long runs", "Compare my last three long runs: pace, heart rate and splits. Am I getting fitter, or just running harder?"),
        ("Easy enough?", "Look at my easy runs from the last month. How much time did I really spend in low heart rate zones?"),
        ("What slowed me down?", "Go through the splits, heart rate and weather of my last run. Where did I slow down, and why?"))),
    "sleep": Topic("Sleep", "The patterns are hard to see one night at a time.", (
        ("Sleep detective", "Look at my last month. What do my worst nights of sleep have in common?"),
        ("Best training days", "Compare how I slept before my best and my worst workouts in the last two months."))),
    "recovery": Topic("Recovery", "Find out whether today is a day to push or to rest.", (
        ("Why am I tired?", "I feel tired today. Look at my sleep, HRV, resting heart rate and training load from the last 10 days. What stands out?"),
        ("Train or rest?", "Look at my training readiness and last night's sleep. Should I do a hard workout today, take it easy, or rest?"),
        ("HRV trend", "Show me my HRV and resting heart rate over the last 6 weeks. Which weeks was I recovering well, and what was I doing then?"))),
    "load": Topic("Training load", "See if you're doing too much, or could do more.", (
        ("Weekly review", "Summarize my training week: volume, intensity, sleep, and how my body handled the load. What should I change next week?"),
        ("Too much, too soon?", "Look at my training load from the last 4 weeks. Am I building up gently, or too fast?"),
        ("Month in numbers", "Give me my month in numbers: workouts, distance, time, average sleep and steps. Compare it with the month before."))),
    "race": Topic("Race predictions and VO2 max", "See how your fitness is changing.", (
        ("Where am I now?", "What are my current race predictions, and how has my VO2 max changed over the last three months?"),
        ("A realistic goal", "Look at my race predictions and my last two months of training. What 10k time could I realistically aim for?"))),
    "plan": Topic("Planning workouts", "Your assistant can write workouts and put them in your Garmin calendar, ready for your watch.", (
        ("A week of runs", "Build me a 3-run week based on my recent training load. " + ASK_FIRST),
        ("Today's workout", FAVORITE),
        ("Plan around recovery", "Check my HRV, resting heart rate and training readiness from the last week, and plan 3 workouts that fit how recovered I am. " + ASK_FIRST),
        ("Race plan", "I'm running a half marathon in 10 weeks. Based on my last two months of training, suggest a realistic goal time and plan the first two weeks."),
        ("Life got in the way", "I can't train on Thursday. Look at my scheduled workouts and suggest how to move this week around. Ask me before you change anything."),
        ("Strength session", "Create a 40-minute strength workout for runners with just dumbbells, and add it to my calendar for Wednesday."))),
    "records": Topic("Records and goals", "One of your records may be closer than you think.", (
        ("The next record", "What are my personal records, and which one am I closest to beating? Look at my training from the last two months."),
        ("Ready for a new best?", "Compare my race predictions with my personal records. At which distance am I ready for a new best?"))),
    "gear": Topic("Shoes and gear", "See what you really train in.", (
        ("Which shoes?", "Which shoes did I use for my runs in the last month, and how far did I run in each pair?"),
        ("Wrong pair", "Garmin has the wrong shoes on my last run. Show me my shoes and switch it to the pair I pick."))),
}

CAR_CHARGE = "Every evening at 8 pm, check my car's battery. If it's below 50%, let me know so I can plug it in."
CAR_WARM = "Every weekday at 6:45 am, check the weather in [your town]. If it's below 5 °C outside, warm my car to 21 °C and tell me."

_CAR_NOTE = (
    "<strong>Good to know:</strong> warming the car and setting the charge limit work with Škoda; "
    "BMW only lets your assistant read. The car doesn&rsquo;t report the outside temperature, so your "
    "assistant checks the weather for your town. No charger at home? Add &ldquo;even if it isn&rsquo;t "
    "plugged in&rdquo;. And before you rely on a scheduled task, check in your AI app that it may start "
    "the heating without waiting for your approval.")
_FOOD_NOTE = "Garmin lists food logging as part of its paid Connect+ plan, so this may not work without it."

# Page sections after the topics: (anchor, topic, trusted-HTML note)
EXTRAS: tuple[tuple[str, Topic, str], ...] = (
    ("car", Topic("Bonus: your car, on a schedule", "Set these up once as a scheduled task in your AI app, and your assistant keeps an eye on the car for you.", (
        ("Never forget to charge", CAR_CHARGE + " Otherwise don't message me."),
        ("Warm car on cold mornings", CAR_WARM),
        ("Locked for the night", "Every night at 10 pm, check that my car is locked and the windows are closed. Only message me if something is open."))), _CAR_NOTE),
    ("car-now", Topic("Bonus: your car, right now", "Or just ask when you need to know.", (
        ("Before you leave", "I'm leaving in 15 minutes. Warm the car to 21 °C, and tell me if the battery is enough for 120 km."),
        ("Enough for the trip?", "I'm driving to [city] and back tomorrow. Is the range enough, or should I charge tonight?"),
        ("Everyday charging", "Set my car's charge limit to 80%."))), ""),
    ("food", Topic("Food", "Just say what you ate.", (
        ("Log a meal", "Log my lunch in Garmin: chicken with rice, about 650 calories. Estimate the protein, carbs and fat."),)), _FOOD_NOTE),
)

_COPY_ICON = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
              'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" '
              'width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 '
              '1 2 2v1"/></svg><span class="done">&#10003;</span>')


def _shown(text: str) -> str:
    return html.escape(text.replace("'", "’"), quote=False)


def _section(anchor: str, topic: Topic, note: str = "") -> str:
    cards = "\n".join(
        f'        <div class="card">\n          <h3>{_shown(title)}'
        f'<button class="copy" type="button" data-copy="{html.escape(prompt)}" title="Copy prompt" '
        f'aria-label="Copy prompt: {html.escape(title)}">{_COPY_ICON}</button></h3>\n'
        f'          <p>&ldquo;{_shown(prompt)}&rdquo;</p>\n        </div>'
        for title, prompt in topic.prompts)
    note = f'\n      <div class="note">{note}</div>' if note else ""
    return (f'  <section id="{anchor}">\n    <div class="wrap">\n'
            f'      <h2 class="sec-h">{_shown(topic.label)}</h2>\n'
            f'      <p class="lede">{_shown(topic.lede)}</p>\n'
            f'      <div class="cards">\n{cards}\n      </div>{note}\n    </div>\n  </section>\n')


def sections_html() -> str:
    """The {PROMPT_SECTIONS} placeholder of templates/prompts.html."""
    return "\n".join([_section(k, t) for k, t in TOPICS.items()]
                     + [_section(k, t, note) for k, t, note in EXTRAS])


def nav_html() -> str:
    """The {PROMPT_NAV} placeholder: one jump link per topic."""
    links = [(k, t.label) for k, t in TOPICS.items()] + [("car", "Bonus: your car")]
    return "\n".join(f'        <a class="chip" href="#{k}">{_shown(label)}</a>' for k, label in links)
