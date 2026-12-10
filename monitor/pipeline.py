"""The end-to-end run: collect, diff, think, record, render, deliver."""

from __future__ import annotations

import fcntl
import re
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import (
    deliver,
    digest as digest_mod,
    gh,
    lagging,
    llm,
    notify,
    noteworthy,
    projects as projects_mod,
    relevance,
    render,
    store,
    voice,
)


class PipelineError(RuntimeError):
    """Raised when a run cannot produce a briefing."""


def _item_key_for(state, link: str) -> str:
    match = re.search(r"github\.com/([^/]+/[^/]+)/(?:pull|issues)/(\d+)", link or "")
    return f"{match.group(1)}#{match.group(2)}" if match else ""


def _judge_needs(cfg, state, briefing: dict, now, log) -> dict:
    """Drop anything already reported that has not moved; cap the rest."""
    items = state.items()
    alert_by_title = {
        (record.get("title") or "").strip(): record for record in state.alerts()
    }
    candidates = []
    for entry in briefing.get("needs_you") or []:
        key = _item_key_for(state, entry.get("link", ""))
        item = items.get(key) or {}
        record = alert_by_title.get((entry.get("title") or "").strip()) or {}
        shown = int(item.get("shown_count") or 0)
        candidates.append(
            {
                **entry,
                "item_key": key,
                "item_state": item.get("state", "open"),
                "idle_days": int(item.get("idle_days") or 0),
                # "seen" counts previous tellings; a shown item has been told at least once.
                "seen_count": max(int(record.get("seen_count") or 1), shown + 1),
                "failing_checks": item.get("checks") == "failing",
            }
        )
    ranked = relevance.rank(cfg, candidates, now)
    judged = relevance.select(cfg, ranked)
    kept_titles = {(row.get("title") or "") for row in judged}
    for row in ranked:
        if (row.get("title") or "") not in kept_titles:
            log(f"held back: {row.get('title', '')[:60]} — {row['judgement']['reason']}")
    state.mark_shown([row.get("item_key", "") for row in judged], now)
    briefing["needs_you"] = [
        {k: v for k, v in row.items() if k not in ("judgement",) and not k.startswith("item_")}
        for row in judged
    ]
    return briefing


def notify_if_worse(cfg, state, lag: dict, now, log, headline: str = "") -> bool:
    """Interrupt only for a genuine escalation, and only a few times a day.

    This is the gate that keeps a five-minute watch loop from becoming a five-minute
    stream of notifications: the loop may look constantly, but silence is the default.
    """
    if not cfg.get("notifications.macos", True):
        return False
    hours = cfg.get("notifications.quiet_hours") or {}
    if notify.in_quiet_hours(now, hours):
        log("notification suppressed: outside waking hours")
        return False

    history = state.get_state("notified", {}) or {}
    candidates = noteworthy.evaluate(cfg, lag, now, history.get("marks") or {})
    decision = noteworthy.gate(cfg, state, candidates, now)
    if not decision["send"]:
        log(f"notification suppressed: {decision['reason']}")
        return False

    body, subtitle = noteworthy.message(cfg, decision["items"], now)
    sent, detail = notify.macos(
        "Secretary",
        body or "Something needs a look.",
        subtitle=subtitle or (headline or "")[:180],
        sound=bool(cfg.get("notifications.sound", True)),
    )
    if sent:
        noteworthy.record(state, decision["items"], now)
    log(f"notification {'sent' if sent else 'failed'}: {body}" + (f" ({detail})" if detail else ""))
    return sent


def _acquire_lock(cfg):
    path = cfg.path("paths.store_dir", "store") / "run.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        handle.close()
        raise PipelineError("another run is already in progress") from exc
    return handle


def run_once(cfg, **kwargs):
    """Serialize runs across processes so two digests never race."""
    handle = _acquire_lock(cfg)
    try:
        return _run_once(cfg, **kwargs)
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def _run_once(
    cfg,
    *,
    send_email: bool = True,
    provider: str | None = None,
    since_hours: float | None = None,
    log=print,
    progress=None,
) -> dict:
    started = time.monotonic()
    tz = ZoneInfo(cfg.get("general.timezone", "Europe/Prague"))
    now = datetime.now(tz)
    state = store.open_store(cfg)
    report = progress or (lambda stage, message: None)
    report("start", "Starting a run")

    spec = llm.resolve(cfg, provider)
    run_id = state.start_run(spec["name"], spec.get("model", ""), now.astimezone(timezone.utc))

    try:
        if since_hours is not None:
            since = now - timedelta(hours=since_hours)
        else:
            since = gh.compute_since(cfg, state.get_state("last_success_at"), now)

        log(f"collecting GitHub data since {since.isoformat(timespec='minutes')} ...")
        report("collect", f"Collecting GitHub data since {since.strftime('%Y-%m-%d %H:%M')}")
        collection = gh.collect(cfg, since, now)
        log(
            f"collected {len(collection['prs'])} PRs, {len(collection['issues'])} issues, "
            f"{len(collection['commits'])} commits across {len(collection['repos'])} repos"
        )

        report(
            "diff",
            f"Collected {len(collection['prs'])} PRs, {len(collection['issues'])} issues "
            f"and {len(collection['commits'])} commits; computing changes",
        )
        state.record_commits(collection["commits"], now)
        diff = state.record_items([*collection["prs"], *collection["issues"]], now)
        current_keys = {item["key"] for item in [*collection["prs"], *collection["issues"]]}
        board = [row for row in state.open_items() if row["key"] in current_keys]
        existing_ideas = state.active_ideas()

        lifecycle = state.resolve_alerts(now)
        if lifecycle["resolved"] or lifecycle["expired"]:
            log(
                f"alert tidy-up: {lifecycle['resolved']} resolved, "
                f"{lifecycle['expired']} expired"
            )
        lag = lagging.assess(cfg, state, now)
        project_rows = projects_mod.summary(cfg, state, now)
        context = digest_mod.build_context(
            cfg,
            collection,
            diff,
            board,
            existing_ideas,
            now,
            notes=state.notes(8),
            project_rows=project_rows,
        )
        system, user = digest_mod.build_prompt(cfg, context)

        degraded = False
        errors: list[str] = []
        error_note = ""
        briefing = None
        used_provider = ""
        used_model = ""
        candidates = [provider or cfg.get("llm.provider")]
        fallback = cfg.get("llm.fallback_provider")
        if fallback and fallback not in candidates:
            candidates.append(fallback)
        for candidate in candidates:
            try:
                candidate_spec = llm.resolve(cfg, candidate)
                log(
                    f"asking {candidate_spec['name']} "
                    f"({candidate_spec.get('model') or 'default'}) for the briefing ..."
                )
                report("think", f"Asking {candidate_spec['name']} for the briefing")
                done = llm.complete(cfg, system, user, provider=candidate)
                briefing = digest_mod.normalize(digest_mod.parse_response(done.text))
                if not briefing["headline"]:
                    raise ValueError("empty headline from model")
                used_provider = done.provider
                used_model = done.model
                if done.attempted:
                    log(f"{candidate} answered with a fallback model after: {done.attempted}")
                log(f"{done.provider} answered as {done.model or 'unknown model'}")
                break
            except Exception as exc:  # noqa: BLE001 - try the next provider
                note = f"{candidate}: {type(exc).__name__}: {exc}"
                errors.append(note)
                log(f"{candidate} failed: {note}")
        error_note = "; ".join(errors)
        if briefing is None:
            degraded = True
            used_provider = "none"
            used_model = ""
            log("all models failed, falling back to a deterministic summary")
            briefing = digest_mod.fallback_digest(context)
        briefing = digest_mod.enforce_links(briefing, context)
        briefing = _judge_needs(cfg, state, briefing, now, log)

        kept, dropped = digest_mod.dedupe_ideas(briefing["ideas"], existing_ideas)
        added = 0
        for idea in kept:
            created, record = state.add_idea(idea, digest_mod.fingerprint(idea), source="digest")
            idea["idea_id"] = record.get("id", "")
            if created:
                added += 1
        for repeat in dropped:
            match = repeat["matches"][0]
            if match.get("id"):
                state.touch_idea(match["id"])
        if dropped:
            log(f"suppressed {len(dropped)} repeated idea(s)")
        briefing["ideas"] = kept

        report("record", "Recording attention points and ideas")
        for entry in briefing.get("needs_you") or []:
            entry["item_key"] = _item_key_for(state, entry.get("link", ""))
        alerts = state.record_alerts(
            briefing.get("needs_you") or [],
            briefing.get("risks") or [],
            {"when": now.isoformat()},
        )
        by_title = {record["title"]: record for record in alerts["needs_you"]}
        for entry in briefing.get("needs_you") or []:
            record = by_title.get((entry.get("title") or "").strip())
            if record:
                entry["alert_id"] = record["id"]
        for project in briefing.get("projects") or []:
            state.record_topic("project", project.get("name") or "Project", project)
        for entry in briefing.get("focus") or []:
            state.record_topic("project", entry["project"], entry)
        for text, record in zip(briefing.get("risks") or [], alerts["risks"]):
            state.record_topic("risk", text, {"text": text}, alert_id=record["id"])
        for action in briefing.get("next_actions") or []:
            state.record_topic("action", action, {"text": action})

        counts = {
            "new": len(diff["new"]),
            "changed": len(diff["changed"]),
            "open": len(board),
            "commits": len(collection["commits"]),
            "scanned": len(collection["prs"]) + len(collection["issues"]),
            "alerts": len(alerts["needs_you"]) + len(alerts["risks"]),
        }
        meta = {
            "when": now,
            "prefix": cfg.get("email.subject_prefix") or "Secretary",
            "provider": used_provider,
            "model": used_model,
            "duration_s": time.monotonic() - started,
            "counts": counts,
            "degraded": degraded,
            "error_note": error_note,
            "run_id": run_id,
            "dashboard_url": f"http://127.0.0.1:{cfg.get('general.port', 8787)}/",
        }
        report("render", "Rendering the briefing")
        paths = render.write_digest(cfg, briefing, meta)

        email_error = ""
        email_subject = ""
        if send_email and cfg.get("email.enabled", True):
            report("deliver", "Sending the email")
            try:
                result = deliver.send_digest(cfg, briefing, meta)
                email_subject = result["subject"]
                log(f"email sent via {result['transport']}: {result['subject']}")
            except Exception as exc:  # noqa: BLE001 - digest is still valid
                email_error = f"{type(exc).__name__}: {exc}"
                log(f"email delivery failed: {email_error}")
        elif not send_email:
            report("deliver", "Email skipped")
            log("email skipped (--no-email)")

        notify_if_worse(cfg, state, lag, now, log, headline=briefing.get("headline") or "")

        state.finish_run(
            run_id,
            status="ok",
            items_scanned=counts["scanned"],
            items_new=counts["new"],
            items_changed=counts["changed"],
            ideas_new=added,
            digest_path=str(paths["json"]),
            error=email_error,
            provider=used_provider,
            model=used_model,
            degraded=degraded,
            error_note=error_note,
        )
        state.set_state("last_success_at", now.isoformat())
        duration = time.monotonic() - started
        report("done", "Finished")
        log(f"briefing written to {paths['md']} ({duration:.1f}s)")
        return {
            "run_id": run_id,
            "digest": briefing,
            "meta": meta,
            "paths": {key: str(value) for key, value in paths.items()},
            "counts": counts,
            "ideas_added": added,
            "ideas_dropped": len(dropped),
            "degraded": degraded,
            "email_error": email_error,
            "email_subject": email_subject,
            "duration_s": duration,
        }
    except Exception as exc:
        state.finish_run(run_id, status="error", error=f"{type(exc).__name__}: {exc}")
        report("error", f"{type(exc).__name__}: {exc}")
        if send_email and cfg.get("notifications.macos", True):
            notify.macos(
                "Secretary — run failed",
                f"{type(exc).__name__}: {exc}"[:160],
                subtitle="",
                sound=bool(cfg.get("notifications.sound", True)),
            )
        raise
