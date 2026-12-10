"""Where the work is falling behind — computed without a model.

This is the answer to "where am I lagging": a page of arithmetic over the store, cheap
enough to run every ten minutes and honest enough to argue with.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from . import projects as projects_mod


def _parse(value) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _days(value, now: datetime) -> int | None:
    parsed = _parse(value)
    return None if parsed is None else max(0, int((now - parsed).total_seconds() // 86400))


def project_pace(cfg, row: dict, now: datetime) -> dict:
    """Needed steps per week vs. what actually happened, for one project."""
    left = row.get("days_left")
    local = row.get("local") or {}
    open_steps = len(local.get("open") or [])
    done_steps = len(local.get("done") or [])
    weeks_left = (left / 7.0) if left and left > 0 else None
    needed = (open_steps / weeks_left) if weeks_left and open_steps else None

    recent = row.get("recent_commits") or []
    week_ago = now - timedelta(days=7)
    commits_last_week = sum(
        1 for commit in recent if (_parse(commit.split(" ")[0]) or now) >= week_ago
    )
    activity_days = row.get("last_activity")
    idle = _days(activity_days, now) if activity_days else None

    # No recorded activity at all is its own kind of late.
    quiet_idle = idle if idle is not None else 999
    if idle is None and not open_steps:
        status = "quiet"
    elif left is not None and left <= 21 and (open_steps or quiet_idle >= 7):
        status = "at_risk"
    elif left is not None and left <= 7 and (open_steps or commits_last_week == 0):
        status = "at_risk"
    elif idle is not None and idle >= 15 and (left is None or left > 21):
        status = "stalled"
    elif needed and needed > 0 and commits_last_week == 0:
        status = "behind"
    elif left is not None and left <= 30 and commits_last_week == 0 and quiet_idle >= 7:
        status = "behind"
    else:
        status = "on_track"

    return {
        "project": row["name"],
        "key": row["key"],
        "days_left": left,
        "open_steps": open_steps,
        "done_steps": done_steps,
        "needed_per_week": round(needed, 1) if needed else None,
        "actual_last_week": commits_last_week,
        "idle_days": idle,
        "status": status,
    }


def assess(cfg, state, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    rows = projects_mod.summary(cfg, state, now)
    pace = [project_pace(cfg, row, now) for row in rows]

    items = state.items().values()
    mine_waiting = []
    reviews_owed = []
    failing = []
    for item in items:
        if item.get("state") != "open":
            continue
        idle = _days(item.get("updated_at"), now) or 0
        involvement = item.get("involvement") or ""
        # Only the window where it is still a live decision. Anything older is abandoned:
        # that belongs in "close it or bury it", not in "you are lagging today".
        if item.get("kind") == "pr" and "author" in involvement and 7 <= idle <= 60:
            mine_waiting.append({"key": item["key"], "idle_days": idle, "title": item.get("title")})
        if "review requested" in involvement and 3 <= idle <= 30:
            reviews_owed.append({"key": item["key"], "idle_days": idle, "title": item.get("title")})
        if item.get("checks") == "failing" and "author" in involvement:
            failing.append({"key": item["key"], "title": item.get("title")})

    behind = [row for row in pace if row["status"] in ("behind", "at_risk", "stalled")]
    lagging_items = len(mine_waiting) + len(reviews_owed) + len(failing)
    abandoned = sorted(
        (
            {"key": item["key"], "idle_days": _days(item.get("updated_at"), now) or 0, "title": item.get("title")}
            for item in items
            if item.get("state") == "open"
            and "author" in (item.get("involvement") or "")
            and (_days(item.get("updated_at"), now) or 0) > 60
        ),
        key=lambda row: -row["idle_days"],
    )[:5]
    return {
        "at": now.isoformat(),
        "projects": pace,
        "behind": behind,
        "mine_waiting": sorted(mine_waiting, key=lambda row: -row["idle_days"])[:5],
        "reviews_owed": sorted(reviews_owed, key=lambda row: -row["idle_days"])[:5],
        "failing": failing[:5],
        "abandoned": abandoned,
        "score": len(behind) + lagging_items,
    }


def summary_line(cfg, report: dict, when=None) -> str:
    from . import voice

    if report["failing"]:
        return voice.line(
            cfg,
            "failing",
            when,
            title=report["failing"][0]["title"][:60] or "a PR",
            reason="failing checks",
        )
    if report["behind"]:
        worst = sorted(
            report["behind"], key=lambda row: row.get("days_left") or 999
        )[0]
        if worst.get("days_left") is not None and worst.get("open_steps"):
            return voice.line(
                cfg,
                "deadline",
                when,
                project=worst["project"],
                days=voice.plural(worst["days_left"], "day"),
                needed=voice.plural(worst["open_steps"], "step"),
            )
        if worst.get("days_left") is not None:
            return voice.line(
                cfg,
                "project_idle",
                when,
                project=worst["project"],
                days=voice.plural(worst["days_left"], "day"),
                idle=voice.plural(worst["idle_days"] or 0, "day"),
            )
        return voice.line(cfg, "behind", when, count=len(report["behind"]))
    if report["reviews_owed"]:
        return voice.line(cfg, "review_owed", when, count=len(report["reviews_owed"]))
    return voice.line(cfg, "all_clear_today", when)
