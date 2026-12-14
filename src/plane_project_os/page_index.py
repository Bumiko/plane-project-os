"""Build a navigable table of contents without breaking CE links to root pages."""
import re
from html import escape
from uuid import UUID

from . import pages

INDEX_KEY = "project-index"
PREFIXES = {
    "source/session-": "Сессии",
    "source/report-": "Отчёты",
    "source/repo-": "Документы репо",
    "source/meeting-": "Встречи",
}
SECTIONS = (*PREFIXES.values(), "Расшифровки", "Исследования", "Документы")
KEYWORDS = (
    ("meeting", "minutes", "встреч", "протокол", "совещани"),
    ("transcript", "расшифров", "стенограмм"),
    ("research", "исследован", "аналитик"),
)


def section(key, name):
    key = key.strip().casefold()
    if key in ("queue", "rules", "current", "limitations"):
        return key
    if key.startswith("queue/"):
        return "Очередь"
    for prefix, label in PREFIXES.items():
        if key.startswith(prefix):
            return label
    if key in ("vision", "roadmap"):
        return key
    if name.strip().casefold() in ("видение", "vision", "roadmap"):
        return "roadmap" if name.strip().casefold() == "roadmap" else "vision"
    text = (key + " " + name).casefold()
    for label, words in zip(("Встречи", "Расшифровки", "Исследования"), KEYWORDS):
        if any(word in text for word in words):
            return label
    return SECTIONS[-1]


def natural(row):
    key = (row.get("external_id") or "").casefold()
    label = key if key.startswith("queue/") and re.match(r"queue/\d", key) else row["name"].casefold()
    return tuple((1, int(x)) if x.isdecimal() else (0, x) for x in re.split(r"(\d+)", label))


def link(row):
    return '<p><a href="{}">{}</a></p>'.format(escape(row["url"], quote=True), escape(row["name"]))


def index(http, project_id, action="preview", expected_version="", change=None):
    pid = str(UUID(project_id))
    if action not in ("preview", "publish"):
        raise ValueError("action: preview or publish")
    groups = {k: [] for k in ("vision", "roadmap", "current", "rules", "queue", "Очередь", "limitations", *SECTIONS)}
    existing = []
    for row in pages.inventory(http, pid):
        key = row.get("external_id") or ""
        if key == INDEX_KEY:
            existing.append(row)
        elif row.get("access") == 0:
            groups[section(key, row["name"])].append(row)
    if len(existing) > 1 or any(r.get("access") != 0 or r.get("external_source") != "project-os-pages"
                                for r in existing):
        return {"status": "conflict", "written": False, "reason": "Index key already in use"}
    counts = {k: len(v) for k, v in groups.items()}
    parts = []
    for name, rows in groups.items():
        if name == SECTIONS[0]:
            parts.append("<h2>Источники</h2>")
        if (name in SECTIONS or name == "Очередь") and rows:
            parts.append(f"<h3>{name} ({len(rows)})</h3>")
        parts.extend(link(row) for row in sorted(rows, key=natural))
    current = existing[0] if existing else {}
    html = "".join(parts)
    if action == "preview":
        return dict(status="ok", counts=counts, description_html=html,
                    index_url=current.get("url"), version=current.get("version"))
    if not change or not change.get("reason", "").strip() or not sum(counts.values()):
        raise ValueError("A non-empty project and change.reason are required")
    if current:
        if not expected_version or current["version"] != expected_version:
            return {"status": "conflict", "written": False, "reason": "Preview the current index first"}
        out = pages.modify(http, pid, current["id"], expected_version, change, html)
    elif expected_version:
        return {"status": "conflict", "written": False, "reason": "Previous index missing"}
    else:
        out = pages.dispatch(http, dict(project_id=pid, action="create", external_id=INDEX_KEY,
                                        name="Навигация по проекту", description_html=html, change=change))
    return {**out, "counts": counts}
