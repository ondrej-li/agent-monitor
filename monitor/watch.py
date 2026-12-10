"""The cheap loop: look, judge, and only ping when something got worse.

Runs every `watch.interval_minutes` (10 by default) and spends no model tokens. Its job is
to keep state current so the dashboard and chat can answer instantly, and to notice the
few transitions that deserve an interruption.
"""

from __future__ import annotations

import fcntl
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import gh, lagging, notify, pipeline, relevance, store


class Busy(RuntimeError):
    """Another watch cycle is still running."""


def _lock(cfg):
    path = cfg.path("paths.store_dir", "store") / "watch.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        handle.close()
        raise Busy("previous watch cycle still running") from exc
    return handle


def cycle(cfg, log=print, notify_me: bool = True) -> dict:
    tz = ZoneInfo(cfg.get("general.timezone", "Europe/Prague"))
    now = datetime.now(tz)
    handle = _lock(cfg)
    state = store.open_store(cfg)
    try:
        last = state.get_state("last_watch_at")
        since = now - timedelta(hours=6)
        collection = gh.collect(cfg, since, now)
        state.record_commits(collection["commits"], now)
        diff = state.record_items([*collection["prs"], *collection["issues"]], now)
        lifecycle = state.resolve_alerts(now)
        lag = lagging.assess(cfg, state, now)

        previous = state.get_state("lagging_score")
        state.set_state("last_watch_at", now.isoformat())
        state.set_state("lagging", lag)
        state.set_state("lagging_score", {"score": lag["score"], "at": now.isoformat()})

        changed = (
            len(diff["new"]) + len(diff["changed"])
            + lifecycle["resolved"] + lifecycle["expired"]
        )
        log(
            f"watch: {len(diff['new'])} new, {len(diff['changed'])} changed, "
            f"{lifecycle['resolved']} resolved, {lifecycle['expired']} expired, "
            f"lagging score {lag['score']}"
            + (f" (was {previous.get('score')})" if previous else "")
        )

        # Always evaluate: a deadline can cross a threshold on a day with no commits at all.
        # The gate decides; most cycles end here with silence.
        pinged = False
        if notify_me and cfg.get("watch.notify", True):
            pinged = pipeline.notify_if_worse(cfg, state, lag, now, log)
        return {
            "at": now.isoformat(),
            "new": len(diff["new"]),
            "changed": len(diff["changed"]),
            "resolved": lifecycle["resolved"],
            "expired": lifecycle["expired"],
            "lagging": lag,
            "pinged": pinged,
            "since": last,
        }
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def stored(cfg) -> dict:
    state = store.open_store(cfg)
    lag = state.get_state("lagging") or {}
    return {
        "last_watch_at": state.get_state("last_watch_at"),
        "lagging": lag,
        "interval_minutes": int(cfg.get("watch.interval_minutes", 10)),
        "line": lagging.summary_line(cfg, lag) if lag else "",
        "quiet": notify.in_quiet_hours(
            datetime.now(ZoneInfo(cfg.get("general.timezone", "Europe/Prague"))),
            cfg.get("notifications.quiet_hours") or {},
        ),
    }
