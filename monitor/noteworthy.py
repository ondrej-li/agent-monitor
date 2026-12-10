"""What deserves an interruption — as opposed to what merely changed.

The watch loop looks every few minutes and says nothing. This module is the gate in front
of Notification Center:

* thresholds that were crossed (a deadline moving under 14/7/3 days, a project sliding to
  at-risk, checks turning red on his own PR, a review request going unanswered);
* never twice for the same thing;
* never more than a few times a day, and never closer together than `min_gap_minutes`;
* never outside waking hours.

The twice-daily executive summary is unaffected: it is a scheduled report, not a ping.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from . import notify, voice

# Deadline thresholds; ping once when a project crosses into each.
DEADLINE_STEPS = (14, 7, 3, 1)


def _fmt(key: str, **fields) -> str:
    return key.format(**fields) if "{" in key else key


def evaluate(cfg, lag: dict, now: datetime, previous: dict | None = None) -> list[dict]:
    """Candidate interruptions, most urgent first."""
    previous = previous or {}
    found: list[dict] = []
    when = now.strftime("%Y-%m-%d")

    for row in lag.get("projects") or []:
        left = row.get("days_left")
        if left is None:
            continue
        crossed = min((step for step in DEADLINE_STEPS if left <= step), default=None)
        if crossed is None:
            continue
        key = f"deadline:{row['key']}:{crossed}"
        if previous.get(key) == when:
            continue
        found.append(
            {
                "key": key,
                "severity": 3 if crossed <= 3 else 2,
                "title": row["project"],
                "message": voice.line(
                    cfg,
                    "deadline" if row.get("open_steps") else "project_idle",
                    now,
                    project=row["project"],
                    days=voice.plural(left, "day"),
                    needed=voice.plural(row.get("open_steps") or 0, "step"),
                    idle=voice.plural(row.get("idle_days") or 0, "day"),
                ),
            }
        )

    for row in lag.get("behind") or []:
        key = f"project:{row['key']}:{row['status']}"
        if previous.get(key) == when:
            continue
        if row.get("days_left") is not None and row.get("days_left", 99) <= 30:
            continue  # the deadline message above says it better
        found.append(
            {
                "key": key,
                "severity": 2,
                "title": row["project"],
                "message": voice.line(
                    cfg, "project_idle", now,
                    project=row["project"],
                    days=voice.plural(row["days_left"], "day") if row.get("days_left") else "no deadline",
                    idle=voice.plural(row.get("idle_days") or 0, "day"),
                ),
            }
        )

    for row in lag.get("failing") or []:
        key = f"failing:{row['key']}"
        if previous.get(key) == when:
            continue
        found.append(
            {
                "key": key,
                "severity": 3,
                "title": row["key"],
                "message": voice.line(cfg, "failing", now, title=row.get("title", "")[:60], reason="checks are failing"),
            }
        )

    for row in lag.get("reviews_owed") or []:
        if row.get("idle_days", 0) < 5:
            continue
        key = f"review:{row['key']}"
        if previous.get(key) == when:
            continue
        found.append(
            {
                "key": key,
                "severity": 1,
                "title": row["key"],
                "message": f"{row.get('title', 'A review')[:70]} has waited {row['idle_days']} days for you.",
            }
        )

    found.sort(key=lambda row: -row["severity"])
    return found


def gate(cfg, state, candidates: list[dict], now: datetime) -> dict:
    """Apply rate limits and dedupe. Returns {send, reason, items}."""
    if not candidates:
        return {"send": False, "reason": "nothing noteworthy", "items": []}

    history = state.get_state("notified", {}) or {}
    min_gap = int(cfg.get("notifications.min_gap_minutes", 120))
    max_day = int(cfg.get("notifications.max_per_day", 4))
    last_at = history.get("last_at")
    today = now.strftime("%Y-%m-%d")
    sent_today = int(history.get("counts", {}).get(today, 0))

    if last_at:
        try:
            gap = (now - datetime.fromisoformat(last_at)).total_seconds() / 60
        except ValueError:
            gap = min_gap
        if gap < min_gap and candidates[0]["severity"] < 3:
            return {"send": False, "reason": f"last ping {int(gap)} min ago", "items": candidates}
    if sent_today >= max_day:
        return {"send": False, "reason": f"daily cap ({max_day}) reached", "items": candidates}

    return {"send": True, "reason": "", "items": candidates}


def record(state, sent: list[dict], now: datetime) -> None:
    history = state.get_state("notified", {}) or {}
    today = now.strftime("%Y-%m-%d")
    marks = history.get("marks", {}) or {}
    for item in sent:
        marks[item["key"]] = today
    counts = history.get("counts", {}) or {}
    counts[today] = int(counts.get(today, 0)) + 1
    # keep the ledger small
    counts = {day: value for day, value in counts.items() if day >= (now - timedelta(days=14)).strftime("%Y-%m-%d")}
    marks = {key: day for key, day in marks.items() if day >= (now - timedelta(days=14)).strftime("%Y-%m-%d")}
    state.set_state("notified", {"last_at": now.isoformat(), "marks": marks, "counts": counts})


def message(cfg, items: list[dict], now: datetime) -> tuple[str, str]:
    """One line for the banner, and a subtitle listing the rest."""
    if not items:
        return "", ""
    top = items[0]
    body = top.get("message") or top.get("title") or ""
    if len(items) == 1:
        return body, ""
    return body, f"+{len(items) - 1} more: " + ", ".join(item["title"] for item in items[1:4])
