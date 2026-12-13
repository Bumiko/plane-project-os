"""task_search: компактный поиск и фильтрация задач по всем проектам пространства.

PQL на CE не работает, поэтому сервер обходит проекты, берёт задачи страницами с `fields=`
(только нужные поля) и фильтрует сам.

Курсор непрозрачный и хранит позицию ВНУТРИ страницы Plane: (номер проекта, курсор Plane,
смещение в странице). Если лимит набран посреди страницы, следующий вызов продолжит с этой же
строки. Курсор привязан к фильтрам, набору проектов, размеру страницы и версии формата (хэш);
при их смене отклоняется. Без пропусков и повторов — пока набор задач не меняется во время обхода.

Расход API: один вызов читает не больше MAX_PAGES_PER_CALL страниц задач. Если бюджет кончился
раньше лимита строк, возвращается next_cursor даже при нуле совпадений. Справочники (проекты,
состояния, метки) кэшируются на CACHE_TTL и грузятся только для проектов с совпадениями.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any

from plane_project_os.http import PlaneHTTP
from plane_project_os.documents import DOC, TITLES, Content, item_url

FIELDS = ("id,sequence_id,name,state,priority,labels,assignees,parent,external_source,external_id,"
          "updated_at,created_at,project,start_date,target_date")
GROUPS = ("backlog", "unstarted", "started", "completed", "cancelled", "triage")
PAGE = int(os.getenv("PLANE_MCP_SEARCH_PAGE", "100"))
MAX_PAGES_PER_CALL = int(os.getenv("PLANE_MCP_SEARCH_MAX_PAGES", "8"))
MAX_DIR_PAGES = 20
CACHE_TTL = float(os.getenv("PLANE_MCP_SEARCH_CACHE_TTL", "300"))
MAX_LIMIT = 100
CURSOR_VERSION = 2

_cache: dict[tuple, tuple[float, Any]] = {}
_cache_lock = threading.Lock()
_loading: dict[tuple, threading.Lock] = {}


class CursorError(ValueError):
    pass


class IncompleteError(RuntimeError):
    """Plane вернул противоречивую пагинацию — выдача была бы неполной без предупреждения."""


def _enc(obj: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj, separators=(",", ":")).encode()).decode()


def _dec(s: str) -> dict:
    try:
        obj = json.loads(base64.urlsafe_b64decode(s.encode()))
    except Exception as exc:  # noqa: BLE001
        raise CursorError("курсор повреждён") from exc
    if not isinstance(obj, dict):
        raise CursorError("курсор повреждён")
    return obj


def _parse_dt(s: str | None) -> datetime | None:
    """ISO-дата или дата-время; без пояса — считается UTC (Plane отдаёт время с поясом)."""
    if not s:
        return None
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _cached(key: tuple, load):
    """Кэш на TTL; параллельные промахи по одному ключу грузят данные один раз."""
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < CACHE_TTL:
            return hit[1]
        loader = _loading.setdefault(key, threading.Lock())
    with loader:
        with _cache_lock:
            hit = _cache.get(key)
            if hit and time.monotonic() - hit[0] < CACHE_TTL:
                return hit[1]
        value = load()
        with _cache_lock:
            _cache[key] = (time.monotonic(), value)
        return value


def _all_pages(http: PlaneHTTP, path: str, **params: Any) -> list[dict]:
    """Все страницы справочника. Ответ без страничной обёртки (просто список) тоже принимается."""
    rows: list[dict] = []
    cursor = None
    seen: set[str] = set()
    for _ in range(MAX_DIR_PAGES):
        body = http.ok(http.get(path, per_page=100, cursor=cursor, **params), "GET", path)
        if isinstance(body, list):
            return rows + body
        rows += body.get("results", [])
        nxt = body.get("next_cursor")
        if not body.get("next_page_results"):
            return rows
        if not nxt or nxt in seen or nxt == cursor:
            # неполные данные не кэшируем: _cached не сохранит значение при исключении
            raise IncompleteError(f"{path}: Plane обещал продолжение, но курсор не продвигается")
        seen.add(nxt)
        cursor = nxt
    raise IncompleteError(f"{path}: справочник больше {MAX_DIR_PAGES} страниц")


class Search:
    def __init__(self, http: PlaneHTTP) -> None:
        self.http = http

    def _projects(self) -> list[dict]:
        def load():
            rows = _all_pages(self.http, "/projects/")
            return sorted(({"id": p["id"], "identifier": p["identifier"], "name": p["name"]} for p in rows),
                          key=lambda p: p["identifier"])
        return _cached((self.http.root, "projects"), load)

    def _state_map(self, pid: str) -> dict[str, dict]:
        def load():
            rows = _all_pages(self.http, f"/projects/{pid}/states/")
            return {s["id"]: {"name": s["name"], "group": s["group"]} for s in rows}
        return _cached((self.http.root, "states", pid), load)

    def _label_map(self, pid: str) -> dict[str, str]:
        def load():
            return {lb["id"]: lb["name"] for lb in _all_pages(self.http, f"/projects/{pid}/labels/")}
        return _cached((self.http.root, "labels", pid), load)

    def run(self, *, text: str = "", projects: list[str] | None = None, state_groups: list[str] | None = None,
            states: list[str] | None = None, labels: list[str] | None = None, priorities: list[str] | None = None,
            assignees: list[str] | None = None, external_source: str = "", parent: str = "",
            updated_since: str = "", limit: int = 30, cursor: str = "", view: str = "all",
            in_body: bool = False) -> dict[str, Any]:
        if view not in ("all", "current", "archive", "documents", "sources", *TITLES):
            raise ValueError("view: all, current, archive, documents, sources, vision, roadmap")
        bodies = bool(text and (in_body or view in ("documents", "sources", *TITLES)))
        fields = FIELDS + (",description_html" if bodies else "")
        limit = max(1, min(int(limit or 30), MAX_LIMIT))
        bad = [g for g in state_groups or [] if g not in GROUPS]
        if bad:
            raise ValueError(f"state_groups: допустимо {', '.join(GROUPS)}; получено {bad}")
        since = _parse_dt(updated_since)

        all_projects = self._projects()
        wanted = [p.strip() for p in projects or [] if p.strip()]
        if wanted:
            index = {**{p["id"].lower(): p for p in all_projects}, **{p["identifier"].lower(): p for p in all_projects}}
            unknown = [w for w in wanted if w.lower() not in index]
            if unknown:
                raise ValueError(f"проекты не найдены: {unknown}; доступны: "
                                 + ", ".join(p["identifier"] for p in all_projects))
            ids = {index[w.lower()]["id"] for w in wanted}
            plist = [p for p in all_projects if p["id"] in ids]
        else:
            plist = all_projects

        filters = dict(view=view, bodies=bodies, text=text.lower(), states=sorted(states or []), groups=sorted(state_groups or []),
                       labels=sorted(label.lower() for label in labels or []), prio=sorted(priorities or []),
                       assignees=sorted(assignees or []), src=external_source, parent=parent,
                       since=updated_since, projects=[p["id"] for p in plist], page=PAGE, v=CURSOR_VERSION)
        fhash = hashlib.sha256(json.dumps(filters, sort_keys=True).encode()).hexdigest()[:16]

        p, c, o = 0, "", 0
        if cursor:
            got = _dec(cursor)
            if got.get("h") != fhash:
                raise CursorError("курсор от другого запроса (фильтры, проекты или формат изменились) — "
                                  "начните без cursor")
            p, c, o = got.get("p"), got.get("c"), got.get("o")
            if not (isinstance(p, int) and isinstance(o, int) and isinstance(c, str)
                    and 0 <= p < len(plist) and 0 <= o < PAGE):
                raise CursorError("курсор повреждён или устарел — начните без cursor")

        rows_out: list[dict] = []
        scanned = pages = 0
        next_pos: dict | None = None
        resumed = bool(cursor)
        while p < len(plist):
            if pages >= MAX_PAGES_PER_CALL:
                next_pos = {"p": p, "c": c, "o": o}
                break
            proj = plist[p]
            path = f"/projects/{proj['id']}/work-items/"
            page = self.http.ok(self.http.get(path, per_page=PAGE, cursor=c or None, fields=fields,
                                              order_by="-created_at"), "GET", path)
            pages += 1
            results = page.get("results", [])
            if resumed and o > len(results):
                raise CursorError("страница стала короче, чем позиция в курсоре — данные изменились; начните без cursor")
            resumed = False
            i = o
            while i < len(results) and len(rows_out) < limit:
                row = results[i]
                i += 1
                scanned += 1
                if self._prefilter(row, filters, since, f"{proj['identifier']}-{row.get('sequence_id')}"):
                    hit = self._finish(proj, row, filters)
                    if hit:
                        if row.get("external_source") == DOC:
                            hit["url"] = item_url(self.http, proj["id"], row["id"])
                        if "_snippet" in row:
                            hit["snippet"] = row["_snippet"]
                        rows_out.append(hit)
            more = bool(page.get("next_page_results"))
            if more and (not page.get("next_cursor") or page.get("next_cursor") == c):
                raise IncompleteError(f"проект {proj['identifier']}: Plane обещал продолжение, но курсор "
                                      "не продвигается — выдача была бы неполной")
            if i < len(results):  # лимит набран посреди страницы
                next_pos = {"p": p, "c": c, "o": i}
                break
            if more:
                p, c, o = p, page["next_cursor"], 0
            else:
                p, c, o = p + 1, "", 0
            if len(rows_out) >= limit:
                next_pos = {"p": p, "c": c, "o": o} if p < len(plist) else None
                break

        return {
            "results": rows_out,
            "count": len(rows_out),
            "scanned": scanned,
            "pages_read": pages,
            "next_cursor": _enc({**next_pos, "h": fhash}) if next_pos else None,
            "projects": [x["identifier"] for x in plist],
            "bounds": "видимые карточки проектов; физический архив Plane, черновики и intake не входят. Без пропусков и повторов, "
                      "пока набор задач не меняется во время обхода",
        }

    @staticmethod
    def _prefilter(row: dict, f: dict, since: datetime | None, ident: str) -> bool:
        """Дешёвые фильтры — без справочников."""
        view = f["view"]
        doc = row.get("external_source") == DOC
        if view != "all" and doc != (view not in ("current", "archive")):
            return False
        if view in TITLES and row.get("external_id") != view:
            return False
        if view == "sources" and not (row.get("external_id") or "").startswith("source/"):
            return False
        if f["text"]:
            hay = " ".join(str(x) for x in (row.get("name"), ident, row.get("external_id"))).lower()
            if f["bodies"]:
                if "description_html" not in row:
                    raise IncompleteError("Plane не вернул description_html для поиска по тексту")
                body = " ".join(Content(row["description_html"] or "").text.split())
                pos = body.lower().find(" ".join(f["text"].split()))
                if pos >= 0:
                    row["_snippet"] = body[max(0, pos - 80):pos + 180]
            if f["text"] not in hay and "_snippet" not in row:
                return False
        if f["states"] and row.get("state") not in f["states"]:
            return False
        if f["prio"] and row.get("priority") not in f["prio"]:
            return False
        if f["assignees"] and not set(f["assignees"]) & set(row.get("assignees") or []):
            return False
        if f["src"] and row.get("external_source") != f["src"]:
            return False
        if f["parent"] and row.get("parent") != f["parent"]:
            return False
        if since and (_parse_dt(row.get("updated_at")) or since) < since:
            return False
        return True

    def _finish(self, proj: dict, row: dict, f: dict) -> dict | None:
        pid = proj["id"]
        st = self._state_map(pid).get(row.get("state") or "", {})
        if f["view"] in ("current", "archive"):
            if not st:
                raise IncompleteError("не удалось определить группу статуса")
            if (f["view"] == "archive") != (st["group"] in ("completed", "cancelled")):
                return None
        if f["groups"] and st.get("group") not in f["groups"]:
            return None
        lmap = self._label_map(pid)
        label_names = [lmap.get(x, x) for x in row.get("labels") or []]
        if f["labels"]:
            have = {x.lower() for x in label_names} | {str(x).lower() for x in row.get("labels") or []}
            if not set(f["labels"]) <= have:
                return None
        ident = f"{proj['identifier']}-{row.get('sequence_id')}"
        return {
            "ident": ident,
            "id": row.get("id"),
            "project_id": pid,
            "name": row.get("name"),
            "state": st.get("name"),
            "group": st.get("group"),
            "priority": row.get("priority"),
            "labels": label_names,
            "assignees": row.get("assignees") or [],
            "parent": row.get("parent"),
            "external": [row.get("external_source"), row.get("external_id")] if row.get("external_id") else None,
            "updated_at": row.get("updated_at"),
        }
