"""How the secretary decides that something is worth saying.

A secretary does not read the whole file aloud. Three questions decide whether an item
earns a line, a notification, or silence:

* material — does it change a decision he has to make?
* novel    — has he already been told, and has anything actually changed since?
* urgent   — is a deadline, a person waiting, or a broken pipeline turning it into today's
             problem?

An item already reported that has not moved is not news, however old it is. That is how
"your PR is 44 days dormant" turns into silence instead of a nag.
"""

from __future__ import annotations

from datetime import datetime, timezone

BANDS = ("now", "soon", "later", "parked", "quiet")

WAITING_HINTS = ("review requested", "review", "waiting", "blocked", "assigned", "failing")


def judge(
    cfg,
    *,
    kind: str,
    title: str,
    why: str = "",
    link: str = "",
    idle_days: int | None = None,
    seen: int = 1,
    item_state: str = "open",
    deadline_days: int | None = None,
    failing_checks: bool = False,
    now: datetime | None = None,
) -> dict:
    """Return {score, band, action, reason}; action is tell, tell_once or drop."""
    now = now or datetime.now(timezone.utc)
    dormant_after = int(cfg.get("relevance.dormant_days", 21))
    seen_before = seen > 1
    text = f"{title} {why}".lower()
    waiting = any(hint in text for hint in WAITING_HINTS)

    if item_state != "open":
        return {"score": 0, "band": "quiet", "action": "drop", "reason": f"already {item_state}"}

    score = 0
    reasons = []
    if failing_checks:
        score += 40
        reasons.append("checks failing")
    if deadline_days is not None:
        if deadline_days <= 3:
            score += 35
            reasons.append(f"deadline in {deadline_days}d")
        elif deadline_days <= 10:
            score += 20
            reasons.append(f"deadline in {deadline_days}d")
    if waiting:
        score += 25
        reasons.append("someone is waiting on you")

    idle = idle_days if idle_days is not None else 0
    if idle <= 2:
        score += 20
        reasons.append("moved recently")
    elif idle <= 7:
        score += 10
    elif idle <= dormant_after:
        score += 1
    else:
        if seen_before:
            return {
                "score": 0,
                "band": "quiet",
                "action": "drop",
                "reason": f"dormant {idle}d and already reported; nothing changed",
            }
        score -= 10
        reasons.append(f"dormant {idle}d")

    if kind == "idea":
        score -= 15
    if kind == "risk":
        score += 5

    if score >= 55:
        band, action = "now", "tell"
    elif score >= 30:
        band, action = "soon", "tell"
    elif score >= 10:
        band, action = "later", "tell"
    elif idle > dormant_after:
        band, action = "parked", "tell_once"
    else:
        band, action = "quiet", "drop"
    return {"score": score, "band": band, "action": action, "reason": ", ".join(reasons) or "low materiality"}


def rank(cfg, candidates: list[dict], now: datetime | None = None) -> list[dict]:
    scored = []
    for candidate in candidates:
        verdict = judge(
            cfg,
            kind=candidate.get("kind", "needs_you"),
            title=candidate.get("title", ""),
            why=candidate.get("why", ""),
            link=candidate.get("link", ""),
            idle_days=candidate.get("idle_days"),
            seen=int(candidate.get("seen_count") or 1),
            item_state=candidate.get("item_state", "open"),
            deadline_days=candidate.get("deadline_days"),
            failing_checks=bool(candidate.get("failing_checks")),
            now=now,
        )
        scored.append({**candidate, "judgement": verdict})
    scored.sort(key=lambda row: row["judgement"]["score"], reverse=True)
    return scored


def select(cfg, ranked: list[dict], limit: int | None = None) -> list[dict]:
    """Pick from already-ranked rows: live first, at most one parked line."""
    allowed = [row for row in ranked if row["judgement"]["action"] in ("tell", "tell_once")]
    parked = [row for row in allowed if row["judgement"]["band"] == "parked"]
    live = [row for row in allowed if row["judgement"]["band"] != "parked"]
    limit = limit if limit is not None else int(cfg.get("relevance.briefing_limit", 5))
    keep = live[:limit]
    if parked and len(keep) < limit:
        keep.append(parked[0])
    return keep


def for_briefing(cfg, candidates: list[dict], limit: int | None = None) -> list[dict]:
    """Judge, then keep only what is worth saying."""
    return select(cfg, rank(cfg, candidates), limit)


def transitions(cfg, previous: dict[str, dict], current: list[dict]) -> list[dict]:
    """Items whose band got worse — the only candidates for an interruption."""
    changed = []
    for row in current:
        verdict = row.get("judgement") or {}
        if verdict.get("action") == "drop":
            continue
        key = row.get("fingerprint") or row.get("id") or row.get("title")
        before = (previous.get(key) or {}).get("band")
        after = verdict.get("band")
        if after in ("now", "soon") and before != after:
            changed.append({**row, "moved_from": before or "new"})
    return changed
