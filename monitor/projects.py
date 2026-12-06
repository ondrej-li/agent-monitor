"""Projects: the things you are actually trying to finish.

A project is configured in config.toml and can combine GitHub repositories with a local
folder (slides, images, notes). The briefing focuses on projects instead of raw repos.
"""

from __future__ import annotations

import pathlib
import re
import unicodedata
from datetime import datetime, timezone

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".tif", ".tiff"}
SLIDE_SUFFIXES = {".key", ".pptx", ".odp", ".pdf"}
DOC_NAMES = {"plan.md", "readme.md", "credits.md"}
CHECKBOX_RE = re.compile(r"^\s*[-*]\s*\[( |x|X)\]\s*(.+?)\s*$")


def configured(cfg) -> list[dict]:
    """Normalise the [[projects]] blocks, keeping config order."""
    projects = []
    seen = set()
    for entry in cfg.get("projects") or []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or entry.get("key") or "").strip()
        if not name:
            continue
        key = str(entry.get("key") or _slug(name))
        if key in seen:
            continue
        seen.add(key)
        projects.append(
            {
                "key": key,
                "name": name,
                "repos": [str(repo) for repo in entry.get("repos") or []],
                "goal": str(entry.get("goal") or "").strip(),
                "deadline": str(entry.get("deadline") or "").strip(),
                "path": str(entry.get("path") or "").strip(),
                "kind": str(entry.get("kind") or ("code" if entry.get("repos") else "local")),
            }
        )
    return projects


def _slug(value: str) -> str:
    folded = unicodedata.normalize("NFKD", value.lower())
    ascii_only = "".join(char for char in folded if not unicodedata.combining(char))
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_only).strip("-")
    return slug or "project"


def repo_index(projects: list[dict]) -> dict[str, str]:
    """Map repository name -> project key."""
    index: dict[str, str] = {}
    for project in projects:
        for repo in project["repos"]:
            index.setdefault(repo, project["key"])
    return index


def read_plan(path: pathlib.Path) -> dict:
    """Read PLAN.md checkboxes and count assets in a project folder."""
    result: dict = {
        "path": str(path),
        "exists": path.exists(),
        "done": [],
        "open": [],
        "images": 0,
        "slides": 0,
        "last_modified": "",
    }
    if not path.exists():
        return result
    plan = path / "PLAN.md"
    if plan.exists():
        for line in plan.read_text(encoding="utf-8", errors="replace").splitlines():
            match = CHECKBOX_RE.match(line)
            if not match:
                continue
            (result["done"] if match.group(1).lower() == "x" else result["open"]).append(
                match.group(2)[:160]
            )
    newest = 0.0
    for file in path.rglob("*"):
        if not file.is_file():
            continue
        suffix = file.suffix.lower()
        name = file.name.lower()
        if suffix in IMAGE_SUFFIXES:
            result["images"] += 1
        elif suffix in SLIDE_SUFFIXES:
            result["slides"] += 1
        elif suffix == ".md" and name not in DOC_NAMES and file.parent != path:
            result["slides"] += 1
        try:
            newest = max(newest, file.stat().st_mtime)
        except OSError:
            continue
    if newest:
        result["last_modified"] = datetime.fromtimestamp(newest, timezone.utc).isoformat()
    return result


def local_state(project: dict) -> dict | None:
    if not project.get("path"):
        return None
    path = pathlib.Path(project["path"]).expanduser()
    return read_plan(path)


def days_left(deadline: str, now: datetime | None = None) -> int | None:
    if not deadline:
        return None
    try:
        when = datetime.fromisoformat(deadline).date()
    except ValueError:
        return None
    today = (now or datetime.now(timezone.utc)).date()
    return (when - today).days


def summary(cfg, state, now: datetime | None = None) -> list[dict]:
    """Per-project status: recent GitHub activity, local assets and the next open step."""
    projects = configured(cfg)
    if not projects:
        return []
    now = now or datetime.now(timezone.utc)
    items = state.items().values()
    commits = state.recent_commits(limit=200)
    rows = []
    for project in projects:
        repos = set(project["repos"])
        project_items = [item for item in items if item.get("repo") in repos]
        open_items = [item for item in project_items if item.get("state") == "open"]
        project_commits = [commit for commit in commits if commit.get("repo") in repos][:5]
        local = local_state(project)
        left = days_left(project["deadline"], now)
        rows.append(
            {
                **project,
                "repos": sorted(repos),
                "open_items": len(open_items),
                "open_titles": [
                    f"#{item.get('number')} {str(item.get('title'))[:70]}"
                    for item in sorted(
                        open_items, key=lambda item: item.get("updated_at") or "", reverse=True
                    )[:4]
                ],
                "recent_commits": [
                    f"{commit.get('date', '')[:10]} {str(commit.get('message'))[:70]}"
                    for commit in project_commits
                ],
                "last_activity": max(
                    [item.get("updated_at") or "" for item in project_items]
                    + [commit.get("date") or "" for commit in project_commits]
                    or [""]
                )[:10],
                "local": local,
                "days_left": left,
                "open_steps": (local or {}).get("open", [])[:5],
                "done_steps": (local or {}).get("done", []),
            }
        )
    return rows


def prompt_view(rows: list[dict]) -> list[dict]:
    """Compact project view for the briefing and chat prompts."""
    view = []
    for row in rows:
        entry = {
            "project": row["name"],
            "goal": row["goal"],
            "kind": row["kind"],
            "repos": row["repos"],
            "open_items": row["open_items"],
            "last_activity": row["last_activity"],
            "recent_commits": row["recent_commits"],
            "open_item_titles": row["open_titles"],
        }
        if row["deadline"]:
            entry["deadline"] = row["deadline"]
            entry["days_left"] = row["days_left"]
        local = row.get("local")
        if local and local.get("exists"):
            entry["local"] = {
                "path": local["path"],
                "slides": local["slides"],
                "images": local["images"],
                "checklist_done": len(local["done"]),
                "checklist_open": len(local["open"]),
                "next_steps": local["open"][:5],
            }
        view.append(entry)
    return view


def topic_thread(project_name: str) -> str:
    """Chat thread for a project card; matches briefing topic chips."""
    from .store import topic_key

    return f"topic:{topic_key('project', project_name)}"
