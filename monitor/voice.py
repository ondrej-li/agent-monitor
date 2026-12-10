"""The secretary's voice: dry, specific, and never twice in the same wording.

Wit here means brevity and a straight face, not jokes. One aside at most, and only when
there is something to be wry about. Everything is deterministic so a repeat run says the
same thing, and rotation is by day so it does not become a catchphrase.
"""

from __future__ import annotations

from datetime import datetime

LINES = {
    "all_clear": [
        "Nothing needs you. Go build something.",
        "Queue is empty. Enjoy it while it lasts.",
        "Nothing on fire. Carry on.",
    ],
    "all_clear_today": [
        "Nothing needs a decision today.",
        "No decisions waiting. Rare and nice.",
    ],
    "dormant_once": [
        "{title} has been asleep for {days} days. Wake it or bury it.",
        "{title} has not moved in {days} days. Close it or schedule it.",
        "{days} days of silence on {title}. Decide and move on.",
    ],
    "blocked": [
        "{title} is blocked: {reason}",
        "Blocked on you: {title} — {reason}",
    ],
    "failing": [
        "{title} is red: {reason}",
        "Checks are failing on {title}. {reason}",
    ],
    "deadline": [
        "{project} has {days} left and {needed} to go.",
        "{days} to {project}, {needed} still open.",
    ],
    "project_idle": [
        "{project}: {days} left, {idle} of silence.",
        "{days} to {project} and nothing has moved in {idle}.",
    ],
    "at_risk": [
        "{project} needed {needed} steps this week and managed {actual}.",
        "{project} is behind pace: {needed} steps a week, {actual} done.",
    ],
    "review_owed": [
        "{count} review(s) have been waiting on you for a while.",
        "You owe {count} review(s).",
    ],
    "behind": [
        "{count} item(s) are behind pace.",
        "Behind on {count} thing(s).",
    ],
    "quiet_run": [
        "Nothing new. The queue is as you left it.",
        "No movement worth reporting.",
    ],
}


def _index(key: str, count: int, when: datetime | None) -> int:
    when = when or datetime.now()
    ordinal = when.toordinal()
    return (hash(key) + ordinal) % max(1, count)


def plural(count, singular: str, plural_form: str | None = None) -> str:
    """"1 step" / "4 steps" — a secretary does not write "1 steps"."""
    count = int(count)
    word = singular if count == 1 else (plural_form or singular + "s")
    return f"{count} {word}"


def style(cfg) -> str:
    return str(cfg.get("voice.style", "dry")).lower()


def line(cfg, key: str, when: datetime | None = None, **fields) -> str:
    """A single sentence for a situation, or \"\" when the voice is off."""
    if style(cfg) == "off":
        return ""
    options = LINES.get(key) or []
    if not options:
        return ""
    text = options[_index(key, len(options), when)]
    try:
        return text.format(**fields)
    except (KeyError, IndexError):
        return text


TONE = """\
Voice: dry and specific, like a good chief of staff. Short sentences, concrete nouns,
numbers where they exist. No praise, no "great job", no exclamation marks. At most one wry
aside per briefing, and only if the data is genuinely funny or absurd. Never joke about
people, deadlines, or anything that could embarrass him in forwarded mail.
"""
