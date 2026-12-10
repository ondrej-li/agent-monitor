"""Command line entry point."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import pathlib
import shutil
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import config as config_mod
from . import (
    chat,
    deliver,
    gh,
    llm,
    notify,
    pipeline,
    projects as projects_mod,
    render,
    server,
    store,
    watch,
)

LAUNCH_AGENTS = pathlib.Path.home() / "Library" / "LaunchAgents"
DIGEST_LABEL = "local.agent-monitor.digest"
SERVER_LABEL = "local.agent-monitor.server"
WATCH_LABEL = "local.agent-monitor.watch"
PATH_ENV = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

TEMPLATE = """\
# agent-monitor configuration. Secrets live in ~/.config/agent-monitor/env.

[general]
timezone = "Europe/Prague"
run_times = ["08:00", "18:00"]   # two digests a day
lookback_hours = 36              # overlap when diffing against the last run
first_run_lookback_days = 7
max_lookback_days = 14
stale_after_days = 7             # open item untouched this long counts as idle
stale_repo_days = 90             # repos pushed to less recently get lower priority
port = 8787

[identity]
login = "your-github-login"
name = "Your Name"
bio = \"\"\"
A few sentences about the work you do. The briefing uses this to keep ideas in your
domain and to judge what an obvious win looks like.
\"\"\"
domains = ["the systems you own", "the projects you maintain"]

# Projects are what you are actually finishing. Each one gets a line in every
# briefing: what moved, and the single best next step. Repositories of a project
# are always collected (never deprioritised). Add a local folder with a PLAN.md
# checklist for non-code projects such as talks or writing.

# [[projects]]
# key = "app"
# name = "My app"
# kind = "code"
# repos = ["your-github-login/my-app"]
# goal = "What done looks like, in one sentence."
# deadline = "2027-03-01"        # optional, shown as days left
#
# [[projects]]
# key = "talk"
# name = "Conference talk"
# kind = "local"
# repos = []
# path = "~/Documents/presentations/my-talk"
# goal = "45 minutes, rehearsed, 20 sourced pictures."

[github]
orgs = []                        # e.g. ["your-company"]
repos = []                       # always-included repositories
own_repos = true                 # every repo under identity.login
own_repo_limit = 200
priority_repos = ["your-github-login/your-main-project"]
max_items = 60
max_pr_details = 15
commit_limit = 100

[llm]
provider = "anthropic"           # anthropic | openai | deepseek | gemini | openrouter | claude_cli
model = "claude-sonnet-5-5"      # or "" to use the provider default
fallback_provider = "claude_cli" # used when the primary provider fails
claude_cli_model = "sonnet"      # CLI alias: follows the current Sonnet
max_tokens = 4000
temperature = 0.2
timeout = 180
claude_cli_timeout = 600         # the CLI is slower than the API

[email]
enabled = true
to = ["you@example.com"]
from = "Agent Monitor <agent@example.com>"
transport = "sendmail_ssh"       # sendmail_ssh | smtp
ssh_host = "deploy@example.com"

[dashboard]
title = "Secretary"
bind = "127.0.0.1"
reload_minutes = 60              # reload the open dashboard every hour; 0 disables

[notifications]
macos = true                     # native Notification Center banners
sound = true
min_gap_minutes = 120            # never closer together than this
max_per_day = 4                  # and never more than this in a day
quiet_hours = { start = 7, end = 20, weekdays_only = true }

[relevance]
dormant_days = 21                # older than this is only mentioned once, then silence
briefing_limit = 5

[voice]
style = "dry"                    # dry | plain | off

[watch]
interval_minutes = 10            # look; do not speak
notify = true

# Durable state lives in files, not in a database.
# [paths]
# store_dir = "store"
"""


def _load(args) -> config_mod.Config:
    path = pathlib.Path(args.config).expanduser() if getattr(args, "config", None) else None
    return config_mod.load(path)


def _state(cfg):
    return store.open_store(cfg)


def _log_factory(cfg):
    log_dir = cfg.ensure_dir("paths.log_dir", "logs")
    path = log_dir / "run.log"

    def log(message: str) -> None:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"{stamp} {message}"
        print(line, flush=True)
        try:
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass

    return log


def cmd_init(cfg, args) -> int:
    target = cfg.source or (cfg.root / "config.toml")
    if target.exists() and not args.force:
        print(f"config already exists: {target}")
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(TEMPLATE, encoding="utf-8")
    config_mod.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    config_mod.ENV_FILE.touch(mode=0o600, exist_ok=True)
    for key in ("paths.data_dir", "paths.store_dir", "paths.digest_dir", "paths.log_dir"):
        cfg.ensure_dir(key, key.split(".")[-1])
    print(f"wrote {target}")
    print(f"secrets file: {config_mod.ENV_FILE}")
    print("next: agent-monitor set-key ANTHROPIC_API_KEY")
    return 0


def cmd_set_key(cfg, args) -> int:
    value = args.value or (sys.stdin.readline().strip() if not sys.stdin.isatty() else "")
    if not value:
        value = getpass.getpass(f"value for {args.name}: ").strip()
    if not value:
        print("no value given", file=sys.stderr)
        return 1
    config_mod.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    lines = []
    if config_mod.ENV_FILE.exists():
        lines = [
            line
            for line in config_mod.ENV_FILE.read_text(encoding="utf-8").splitlines()
            if line.split("=", 1)[0].strip() != args.name
        ]
    lines.append(f"{args.name}={value}")
    config_mod.ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    config_mod.ENV_FILE.chmod(0o600)
    print(f"stored {args.name} in {config_mod.ENV_FILE} (mode 600)")
    return 0


def cmd_collect(cfg, args) -> int:
    tz = ZoneInfo(cfg.get("general.timezone", "Europe/Prague"))
    now = datetime.now(tz)
    if args.since_hours:
        since = now - timedelta(hours=args.since_hours)
    else:
        since = gh.compute_since(cfg, _state(cfg).get_state("last_success_at"), now)
    collection = gh.collect(cfg, since, now)
    if args.json:
        print(json.dumps(collection, indent=2, ensure_ascii=False))
        return 0
    print(f"since {since.isoformat(timespec='minutes')}  ({len(collection['repos'])} repos)")
    print(f"commits: {len(collection['commits'])}")
    for commit in collection["commits"][:8]:
        print(f"  {commit['date'][:16]} {commit['repo']}: {commit['message'][:70]}")
    print(f"PRs: {len(collection['prs'])}  issues: {len(collection['issues'])}")
    for item in sorted(collection["prs"], key=lambda i: i["updated_at"] or "", reverse=True)[:8]:
        print(
            f"  [{item['state']:<6}] {item['repo']}#{item['number']} "
            f"({','.join(item['involvement'])}) {item['title'][:60]}"
        )
    for item in sorted(collection["issues"], key=lambda i: i["updated_at"] or "", reverse=True)[:8]:
        print(
            f"  [{item['state']:<6}] {item['repo']}#{item['number']} "
            f"({','.join(item['involvement'])}) {item['title'][:60]}"
        )
    return 0


def cmd_backfill(cfg, args) -> int:
    """Collect and record history without producing a briefing."""
    from datetime import datetime as _dt, timedelta as _td

    state = _state(cfg)
    now = _dt.now().astimezone()
    since = now - _td(days=args.days)
    collection = gh.collect(cfg, since, now)
    state.record_commits(collection["commits"], now)
    state.record_items([*collection["prs"], *collection["issues"]], now)
    print(
        f"recorded {len(collection['commits'])} commits and "
        f"{len(collection['prs']) + len(collection['issues'])} items since "
        f"{since.date()} ({len(collection['repos'])} repos)"
    )
    for row in projects_mod.summary(cfg, state):
        print(f"  {row['name']}: {len(row['recent_commits'])} commits · {row['open_items']} open")
    return 0


def cmd_run(cfg, args) -> int:
    log = _log_factory(cfg)
    result = pipeline.run_once(
        cfg,
        send_email=not args.no_email,
        provider=args.provider,
        since_hours=args.since_hours,
        log=log,
    )
    briefing = result["digest"]
    print()
    print(briefing.get("headline", ""))
    print(f"  needs you: {len(briefing.get('needs_you') or [])}")
    print(f"  ideas: {len(briefing.get('ideas') or [])} new ({result['ideas_added']} added, "
          f"{result['ideas_dropped']} repeat(s) suppressed)")
    print(f"  files: {result['paths']['md']}")
    if result["degraded"]:
        print(f"  note: deterministic summary ({result['meta'].get('error_note')})", file=sys.stderr)
    if result["email_error"]:
        print(f"  email error: {result['email_error']}", file=sys.stderr)
    return 0


def cmd_serve(cfg, args) -> int:
    server.serve(cfg, port=args.port)
    return 0


def _days_until(value: str) -> int | None:
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (when - datetime.now(when.tzinfo)).days


def _check(ok: bool, label: str, detail: str = "") -> bool:
    mark = "✓" if ok else "✗"
    print(f" {mark} {label}" + (f" — {detail}" if detail else ""))
    return ok


def cmd_doctor(cfg, args) -> int:
    failures = 0
    print("agent-monitor doctor")
    failures += not _check(cfg.source is not None, "config file", str(cfg.source or "not found"))

    try:
        login = json.loads(
            subprocess.run(
                ["gh", "api", "user"], capture_output=True, text=True, timeout=20
            ).stdout
        ).get("login", "")
        failures += not _check(login == cfg.get("identity.login"), "gh auth", login or "not logged in")
    except Exception as exc:  # noqa: BLE001
        failures += not _check(False, "gh auth", str(exc))

    try:
        state = _state(cfg)
        counts = state.counts()
        failures += not _check(
            True,
            "store",
            f"{counts['items']} items · {counts['ideas']} ideas · {counts['alerts']} alerts "
            f"· {counts['notes']} notes ({state.root})",
        )
    except Exception as exc:  # noqa: BLE001
        failures += not _check(False, "store", str(exc))

    try:
        spec = llm.resolve(cfg)
        if spec["style"] == "cli":
            binary = cfg.get("llm.claude_cli_bin", "npx")
            failures += not _check(
                bool(shutil.which(binary) or shutil.which("claude")),
                "llm",
                f"{spec['name']} via CLI",
            )
        else:
            key = cfg.secret(spec["key_env"])
            failures += not _check(
                bool(key),
                "llm",
                f"{spec['name']} / {spec['model']} — {'key present' if key else 'key MISSING (' + spec['key_env'] + ')'}",
            )
    except Exception as exc:  # noqa: BLE001
        failures += not _check(False, "llm", str(exc))

    transport = cfg.get("email.transport")
    if transport == "sendmail_ssh":
        host = cfg.get("email.ssh_host")
        ok = False
        detail = f"ssh {host}"
        if host:
            try:
                proc = subprocess.run(
                    ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "StrictHostKeyChecking=accept-new", host, "true"],
                    capture_output=True,
                    timeout=20,
                )
                ok = proc.returncode == 0
                if not ok:
                    detail += f" — {(proc.stderr or b'').decode()[:120]}"
            except Exception as exc:  # noqa: BLE001
                detail += f" — {exc}"
        failures += not _check(ok, "email", detail)
    else:
        failures += not _check(bool(cfg.get("email.smtp_host")), "email", f"smtp {cfg.get('email.smtp_host')}")

    try:
        runs = _state(cfg).runs(1)
        if runs:
            run = runs[0]
            healthy = run.get("status") == "ok" and not run.get("degraded")
            detail = f"{run.get('status')} · {run.get('provider') or '-'}/{run.get('model') or '-'}"
            if run.get("degraded"):
                detail += " · DEGRADED (deterministic summary)"
            if run.get("degraded") and run.get("error_note"):
                detail += f" · {run['error_note'][:120]}"
            failures += not _check(healthy, "last run", detail)
    except Exception as exc:  # noqa: BLE001
        failures += not _check(False, "last run", str(exc))

    expiry = _state(cfg).get_state("cli_credential_expires_at")
    if expiry:
        days = _days_until(expiry)
        if days is None:
            _check(True, "claude credential", expiry)
        else:
            failures += not _check(days > 3, "claude credential", f"expires {expiry[:10]} ({days}d)")

    port = cfg.get("general.port", 8787)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as response:
            failures += not _check(response.status == 200, "dashboard", f"up on :{port}")
    except Exception:  # noqa: BLE001
        failures += not _check(False, "dashboard", f"not reachable on :{port} (run: agent-monitor serve)")

    uid = os.getuid()
    loaded = []
    for label in (DIGEST_LABEL, WATCH_LABEL, SERVER_LABEL):
        proc = subprocess.run(
            ["launchctl", "print", f"gui/{uid}/{label}"], capture_output=True, text=True
        )
        loaded.append(proc.returncode == 0)
    failures += not _check(
        all(loaded), "launchd", f"digest={loaded[0]} watch={loaded[1]} server={loaded[2]}"
    )

    notify_enabled = bool(cfg.get("notifications.macos", True))
    notify_available = sys.platform == "darwin" and bool(shutil.which("osascript"))
    if notify_enabled:
        failures += not _check(notify_available, "notifications", "macOS via osascript")
    else:
        _check(True, "notifications", "disabled")

    print()
    print("all checks passed" if not failures else f"{failures} check(s) need attention")
    return 0 if not failures else 1


def _plist(label: str, program: list[str], workdir: pathlib.Path, *, calendar=None,
           keep_alive=False, run_at_load=False, start_interval: int | None = None,
           out: pathlib.Path, err: pathlib.Path) -> str:
    args = "".join(f"<string>{render.esc(arg)}</string>" for arg in program)
    interval_xml = (
        f"<key>StartInterval</key><integer>{int(start_interval)}</integer>"
        if start_interval
        else ""
    )
    calendar_xml = ""
    if calendar:
        entries = "".join(
            f"<dict><key>Hour</key><integer>{hour}</integer>"
            f"<key>Minute</key><integer>{minute}</integer></dict>"
            for hour, minute in calendar
        )
        calendar_xml = f"<key>StartCalendarInterval</key><array>{entries}</array>"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>{render.esc(label)}</string>
<key>ProgramArguments</key><array>{args}</array>
<key>WorkingDirectory</key><string>{render.esc(str(workdir))}</string>
<key>EnvironmentVariables</key><dict>
  <key>PATH</key><string>{PATH_ENV}</string>
  <key>PYTHONPATH</key><string>{render.esc(str(workdir))}</string>
</dict>
{calendar_xml}
{interval_xml}
<key>RunAtLoad</key><{'true' if run_at_load else 'false'}/>
<key>KeepAlive</key><{'true' if keep_alive else 'false'}/>
<key>StandardOutPath</key><string>{render.esc(str(out))}</string>
<key>StandardErrorPath</key><string>{render.esc(str(err))}</string>
</dict></plist>
"""


def _bootout(label: str) -> None:
    subprocess.run(
        ["launchctl", "bootout", f"gui/{os.getuid()}/{label}"], capture_output=True
    )



def cmd_install(cfg, args) -> int:
    LAUNCH_AGENTS.mkdir(parents=True, exist_ok=True)
    log_dir = cfg.ensure_dir("paths.log_dir", "logs")
    python = sys.executable
    times = []
    for value in cfg.get("general.run_times") or ["08:00", "18:00"]:
        hour, minute = str(value).split(":")
        times.append((int(hour), int(minute)))

    digest = _plist(
        DIGEST_LABEL,
        [python, "-m", "monitor.cli", "run"],
        cfg.root,
        calendar=times,
        out=log_dir / "digest.out.log",
        err=log_dir / "digest.err.log",
    )
    watch_xml = _plist(
        WATCH_LABEL,
        [python, "-m", "monitor.cli", "watch"],
        cfg.root,
        start_interval=int(cfg.get("watch.interval_minutes", 10)) * 60,
        run_at_load=False,
        out=log_dir / "watch.out.log",
        err=log_dir / "watch.err.log",
    )
    srv = _plist(
        SERVER_LABEL,
        [python, "-m", "monitor.cli", "serve"],
        cfg.root,
        keep_alive=True,
        run_at_load=True,
        out=log_dir / "server.out.log",
        err=log_dir / "server.err.log",
    )
    for label, xml in (
        (DIGEST_LABEL, digest),
        (WATCH_LABEL, watch_xml),
        (SERVER_LABEL, srv),
    ):
        destination = LAUNCH_AGENTS / f"{label}.plist"
        destination.write_text(xml, encoding="utf-8")
        _bootout(label)
        proc = subprocess.run(
            ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(destination)],
            capture_output=True,
            text=True,
        )
        status = "loaded" if proc.returncode == 0 else f"error: {proc.stderr.strip()[:160]}"
        print(f"{label}: {status}")

    if not args.no_link:
        target = pathlib.Path("/opt/homebrew/bin/agent-monitor")
        if target.parent.exists() and os.access(target.parent, os.W_OK):
            if target.is_symlink() or target.exists():
                target.unlink()
            target.symlink_to(cfg.root / "bin" / "agent-monitor")
            print(f"linked {target} -> {cfg.root / 'bin' / 'agent-monitor'}")
    print("dashboard: http://127.0.0.1:%s/" % cfg.get("general.port", 8787))
    return 0


def cmd_uninstall(cfg, args) -> int:
    for label in (DIGEST_LABEL, WATCH_LABEL, SERVER_LABEL):
        _bootout(label)
        path = LAUNCH_AGENTS / f"{label}.plist"
        if path.exists():
            path.unlink()
        print(f"removed {label}")
    target = pathlib.Path("/opt/homebrew/bin/agent-monitor")
    if target.is_symlink():
        target.unlink()
        print(f"removed {target}")
    return 0


def cmd_ideas(cfg, args) -> int:
    state = _state(cfg)
    if args.action == "list":
        for entry in state.ideas():
            link = f" {entry['link']}" if entry.get("link") else ""
            print(f"{entry['id']} [{entry['status']:<9}] {entry['effort'] or 'M'} "
                  f"{entry['title']} ({entry.get('area') or '-'}){link}")
        return 0
    if not args.id:
        print("an id is required for accept/dismiss", file=sys.stderr)
        return 1
    status = "accepted" if args.action == "accept" else "dismissed"
    if not state.set_idea_status(args.id, status):
        print(f"unknown idea: {args.id}", file=sys.stderr)
        return 1
    print(f"idea {args.id} -> {status}")
    return 0


def cmd_ask(cfg, args) -> int:
    message = " ".join(args.message).strip()
    result = chat.ask_once(cfg, args.thread, message, log=lambda _message: None)
    if "error" in result:
        print(f"error: {result['error']}", file=sys.stderr)
        return 1
    print(result["reply"])
    for action in result.get("applied") or []:
        detail = action.get("title") or action.get("text") or ""
        print(f"  [{action['type']}:{action['status']}] {detail}")
    return 0


def cmd_render(cfg, args) -> int:
    """Re-render an existing digest JSON (no model call)."""
    if args.path:
        source = pathlib.Path(args.path).expanduser()
    else:
        runs = [run for run in _state(cfg).runs(10) if run.get("digest_path")]
        if not runs:
            print("no digest yet", file=sys.stderr)
            return 1
        source = pathlib.Path(runs[0]["digest_path"])
    payload = render.load_digest(source)
    if not payload:
        print(f"cannot read a digest from {source}", file=sys.stderr)
        return 1
    paths = render.write_digest(cfg, payload["digest"], payload["meta"])
    print(f"rewrote {paths['md']}")
    print(f"        {paths['html']}")
    return 0


def cmd_watch(cfg, args) -> int:
    try:
        result = watch.cycle(cfg, log=_log_factory(cfg), notify_me=not args.no_notify)
    except watch.Busy as exc:
        print(f"skipped: {exc}")
        return 0
    print(
        f"{result['new']} new · {result['changed']} changed · "
        f"{result['resolved']} resolved · {result['expired']} expired · "
        f"lagging {result['lagging']['score']}"
        + (" · pinged" if result["pinged"] else "")
    )
    return 0


def cmd_projects(cfg, args) -> int:
    state = _state(cfg)
    rows = projects_mod.summary(cfg, state)
    if not rows:
        print("no [[projects]] configured", file=sys.stderr)
        return 1
    for row in rows:
        local = row.get("local") or {}
        print(f"{row['name']}  [{row['key']}]")
        if row["goal"]:
            print(f"  goal: {row['goal']}")
        if row["deadline"]:
            print(f"  deadline: {row['deadline']} ({row['days_left']} days left)")
        print(f"  repos: {', '.join(row['repos']) or '-'} · open items: {row['open_items']}")
        if row["last_activity"]:
            print(f"  last activity: {row['last_activity']}")
        for commit in row["recent_commits"][:3]:
            print(f"    · {commit}")
        if local.get("exists"):
            done = len(local.get("done") or [])
            open_steps = local.get("open") or []
            print(
                f"  local: {local['path']} · checklist {done}/{done + len(open_steps)}"
                f" · {local.get('slides', 0)} slides · {local.get('images', 0)} images"
            )
            for step in open_steps[:3]:
                print(f"    [ ] {step}")
        print()
    return 0


def cmd_llm_check(cfg, args) -> int:
    provider = args.provider or cfg.get("llm.provider")
    print(f"provider chain: {provider}" + (
        f" -> {cfg.get('llm.fallback_provider')}" if cfg.get("llm.fallback_provider") else ""
    ))
    failures = 0
    chain = [provider]
    fallback = cfg.get("llm.fallback_provider")
    if fallback and fallback not in chain:
        chain.append(fallback)
    for candidate in chain:
        try:
            result = llm.ping(cfg, provider=candidate)
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            failures += 1
            print(f"  ✗ {candidate}: {type(exc).__name__}: {exc}")
            continue
        print(
            f"  ✓ {candidate}: {result['provider']} answered as {result['model'] or 'unknown'} "
            f"in {result['seconds']}s"
        )
        if result.get("attempted"):
            print(f"    fallback used after: {result['attempted']}")
        expiry = llm.credential_expiry()
        if expiry:
            print(f"    CLI credential expires: {expiry}")
            _state(cfg).set_state("cli_credential_expires_at", expiry)
        return 0
    return 1 if failures else 0


def cmd_test_notification(cfg, args) -> int:
    sent, detail = notify.macos(
        "Secretary",
        "Notifications work. New alerts will look like this.",
        subtitle="agent-monitor test",
        sound=True,
    )
    if not sent:
        print(f"notification failed: {detail}", file=sys.stderr)
        return 1
    print("notification sent")
    return 0


def cmd_test_email(cfg, args) -> int:
    result = deliver.send_test(cfg)
    print(f"sent via {result['transport']}: {result['subject']}")
    return 0


def cmd_status(cfg, args) -> int:
    runs = _state(cfg).runs(5)
    if not runs:
        print("no runs yet")
        return 0
    for run in runs:
        print(
            f"{run['started_at'][:16]}  {run['status']:<7}  new={run['items_new'] or 0} "
            f"changed={run['items_changed'] or 0} ideas={run['ideas_new'] or 0}"
            + (f"  error={run['error'][:80]}" if run.get("error") else "")
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-monitor", description="Personal engineering secretary")
    parser.add_argument("--config", help="path to config.toml")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="write a starter config.toml")
    init.add_argument("--force", action="store_true")
    init.set_defaults(func=cmd_init)

    set_key = sub.add_parser("set-key", help="store a secret in ~/.config/agent-monitor/env")
    set_key.add_argument("name")
    set_key.add_argument("--value", help="value (otherwise read from stdin or prompt)")
    set_key.set_defaults(func=cmd_set_key)

    collect = sub.add_parser("collect", help="collect GitHub data and print a summary")
    collect.add_argument("--json", action="store_true")
    collect.add_argument("--since-hours", type=float)
    collect.set_defaults(func=cmd_collect)

    run = sub.add_parser("run", help="produce a briefing (and email it)")
    run.add_argument("--no-email", action="store_true")
    run.add_argument("--provider", help="override llm.provider")
    run.add_argument("--since-hours", type=float)
    run.set_defaults(func=cmd_run)

    serve = sub.add_parser("serve", help="run the local dashboard")
    serve.add_argument("--port", type=int)
    serve.set_defaults(func=cmd_serve)

    doctor = sub.add_parser("doctor", help="check config, auth, llm, mail and launchd")
    doctor.set_defaults(func=cmd_doctor)

    install = sub.add_parser("install", help="install launchd jobs (digest + dashboard)")
    install.add_argument("--no-link", action="store_true", help="do not symlink into /opt/homebrew/bin")
    install.set_defaults(func=cmd_install)

    uninstall = sub.add_parser("uninstall", help="remove the launchd jobs")
    uninstall.set_defaults(func=cmd_uninstall)

    ideas = sub.add_parser("ideas", help="inspect or update the idea ledger")
    ideas.add_argument("action", choices=["list", "accept", "dismiss"])
    ideas.add_argument("id", nargs="?")
    ideas.set_defaults(func=cmd_ideas)

    ask = sub.add_parser("ask", help="ask the secretary (same chat as the dashboard)")
    ask.add_argument("message", nargs="+")
    ask.add_argument("--thread", default="general", help="general, or item:owner/repo#123")
    ask.set_defaults(func=cmd_ask)

    re_render = sub.add_parser("render", help="re-render a digest (latest by default)")
    re_render.add_argument("path", nargs="?")
    re_render.set_defaults(func=cmd_render)

    backfill = sub.add_parser("backfill", help="record history for tracked projects")
    backfill.add_argument("--days", type=int, default=30)
    backfill.set_defaults(func=cmd_backfill)

    watch_cmd = sub.add_parser("watch", help="one cheap watch cycle (no model calls)")
    watch_cmd.add_argument("--no-notify", action="store_true")
    watch_cmd.set_defaults(func=cmd_watch)

    proj = sub.add_parser("projects", help="show configured projects and their progress")
    proj.set_defaults(func=cmd_projects)

    llm_check = sub.add_parser("llm-check", help="round-trip the configured model and report it")
    llm_check.add_argument("--provider", help="check a specific provider")
    llm_check.set_defaults(func=cmd_llm_check)

    test_notification = sub.add_parser("test-notification", help="show a macOS notification")
    test_notification.set_defaults(func=cmd_test_notification)

    test_email = sub.add_parser("test-email", help="send a delivery test")
    test_email.set_defaults(func=cmd_test_email)

    status = sub.add_parser("status", help="show recent runs")
    status.set_defaults(func=cmd_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cfg = _load(args)
    except config_mod.ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    try:
        return args.func(cfg, args)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # noqa: BLE001 - top-level reporting
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
