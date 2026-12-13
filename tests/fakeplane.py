"""Поддельный Plane CE 1.5.1 — повторяет поведение, найденное разведкой 12.12 на песочнице.

- ключ: проверка `exists()` и вставка НЕатомарны (`race_delay` открывает окно гонки);
- GET с обеими частями ключа → один объект / 404 / 500 при дублях; с одной частью — фильтр игнорируется;
- связи: одна на упорядоченную пару после разворота blocking/start_after/finish_after; DELETE → 405;
- постраничный вывод с курсором `per:page:0`;
- инъекции сбоев: `fail_next[(method, suffix)] = "timeout_after" | "timeout_before" | 429 | 500 | 403`.
- видимость: обычный список не показывает архив и черновики (`hidden=True`), точный поиск по
  ключу и GET по id — показывают (поэтому дубль в архиве даёт 500 на точном поиске);
- `commit_delay`: POST проходит проверку ключа, клиент получает тайм-аут, а вставка случается
  позже в фоне (запоздавшая фиксация).
Подменяет `plane_project_os.http._raw_request` — то есть ниже общего ограничителя, через
который ходят и наш клиент, и SDK upstream; учёт запросов остаётся в пути и измерим.
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from typing import Any

import requests

ROOT = "http://plane.test/api/v1/workspaces/ws"
REVERSE = {"blocking": "blocked_by", "start_after": "start_before", "finish_after": "finish_before"}


class FakeResp:
    def __init__(self, status: int, body: Any = None, headers: dict | None = None) -> None:
        self.status_code = status
        self._body = body
        self.headers = {"content-type": "application/json", **(headers or {})}
        self.content = b"" if body is None else json.dumps(body).encode()
        self.reason = "fake"
        self.text = self.content.decode()

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakePlane:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.projects: dict[str, dict] = {}
        self.items: dict[str, dict] = {}
        self.relations: list[tuple[str, str, str]] = []  # (issue, related, type) — как в БД
        self.states: dict[str, list[dict]] = {}
        self.labels: dict[str, list[dict]] = {}
        self.race_delay = 0.0
        self.commit_delay = 0.0
        self.late: list[threading.Thread] = []
        self.stuck_cursor = False  # Plane обещает продолжение, но отдаёт тот же курсор
        self.kwargs_log: list[dict] = []
        self.fail_next: dict[tuple[str, str], Any] = {}
        self.calls: list[tuple[str, str]] = []
        self.seq: dict[str, int] = {}

    # --- наполнение ---
    def add_project(self, ident: str) -> str:
        pid = str(uuid.uuid4())
        self.projects[pid] = {"id": pid, "identifier": ident, "name": ident}
        self.states[pid] = [{"id": f"{pid}-s-{g}", "name": g.title(), "group": g}
                            for g in ("backlog", "unstarted", "started", "completed", "cancelled")]
        self.labels[pid] = [{"id": f"{pid}-l-{n}", "name": n} for n in ("bug", "ждёт: владелец")]
        self.seq[pid] = 0
        return pid

    def add_item(self, pid: str, name: str, **kw) -> dict:
        self.seq[pid] += 1
        item = {"id": str(uuid.uuid4()), "project": pid, "name": name, "sequence_id": self.seq[pid],
                "state": f"{pid}-s-backlog", "priority": "none", "labels": [], "assignees": [], "parent": None,
                "external_source": None, "external_id": None, "start_date": None, "target_date": None,
                "description_html": "", "created_at": f"2026-12-{10 + self.seq[pid] % 9:02d}T00:00:00+00:00",
                "updated_at": "2026-12-12T00:00:00+00:00", **kw}
        self.items[item["id"]] = item
        return item

    # --- маршрутизация ---
    def handle(self, method: str, url: str, params=None, json_=None) -> FakeResp:
        assert url.startswith(ROOT), url
        path = url[len(ROOT):]
        self.calls.append((method, path))
        for (m, suffix), fail in list(self.fail_next.items()):
            if m == method and path.endswith(suffix):
                del self.fail_next[(m, suffix)]
                if fail == "timeout_before":
                    raise requests.Timeout("fake timeout before processing")
                if fail == "timeout_late_commit":
                    t = threading.Thread(target=lambda: (threading.Event().wait(self.commit_delay),
                                                         self._dispatch(method, path, params or {}, json_)))
                    t.start()
                    self.late.append(t)
                    raise requests.Timeout("fake timeout; commit happens later")
                if fail == "timeout_after":
                    self._dispatch(method, path, params or {}, json_)
                    raise requests.Timeout("fake timeout after processing")
                if fail == "text200":
                    return FakeResp(200, "<html>oops</html>")
                if fail == 429:
                    return FakeResp(429, {"error_code": 5900}, {"Retry-After": "1"})
                return FakeResp(int(fail), {"error": "injected"})
        return self._dispatch(method, path, params or {}, json_)

    def _dispatch(self, method, path, params, body) -> FakeResp:
        if path == "/projects/" and method == "GET":
            return FakeResp(200, self._page(list(self.projects.values()), params))
        m = re.fullmatch(r"/projects/([^/]+)/(states|labels)/", path)
        if m:
            return FakeResp(200, self._page(getattr(self, m.group(2))[m.group(1)], params))
        m = re.fullmatch(r"/projects/([^/]+)/work-items/", path)
        if m:
            return self._items(m.group(1), method, params, body)
        m = re.fullmatch(r"/projects/([^/]+)/work-items/([^/]+)/", path)
        if m:
            return self._item(m.group(1), m.group(2), method, params, body)
        m = re.fullmatch(r"/projects/([^/]+)/work-items/([^/]+)/relations/", path)
        if m:
            return self._rel(m.group(1), m.group(2), method, body)
        return FakeResp(404, {"error": "Page not found."})

    def _page(self, rows, params):
        per = int(params.get("per_page") or 100)
        cur = params.get("cursor")
        page = int(cur.split(":")[1]) if cur else 0
        chunk = rows[page * per:(page + 1) * per]
        more = (page + 1) * per < len(rows)
        fields = params.get("fields")
        if fields:
            keep = set(fields.split(","))
            chunk = [{k: v for k, v in r.items() if k in keep} for r in chunk]
        return {"results": chunk, "total_count": len(rows), "count": len(chunk),
                "next_cursor": (cur or f"{per}:0:0") if self.stuck_cursor else f"{per}:{page + 1}:0", "prev_cursor": f"{per}:{page - 1}:1",
                "next_page_results": more, "prev_page_results": page > 0, "total_pages": 1,
                "total_results": len(rows), "grouped_by": None, "sub_grouped_by": None, "extra_stats": None}

    def _visible(self, pid):
        return sorted((i for i in self.items.values() if i["project"] == pid and not i.get("hidden")),
                      key=lambda i: i["sequence_id"], reverse=True)

    def _items(self, pid, method, params, body):
        if pid not in self.projects:
            return FakeResp(404, {"error": "The requested resource does not exist."})
        if method == "GET":
            ext_id, src = params.get("external_id"), params.get("external_source")
            if ext_id and src:
                hits = [i for i in self.items.values() if i["project"] == pid and i["external_id"] == ext_id
                        and i["external_source"] == src]
                if not hits:
                    return FakeResp(404, {"error": "The requested resource does not exist."})
                if len(hits) > 1:
                    return FakeResp(500, {"error": "MultipleObjectsReturned"})
                return FakeResp(200, hits[0])
            return FakeResp(200, self._page(self._visible(pid), params))
        if method == "POST":
            ext_id, src = body.get("external_id"), body.get("external_source")
            if ext_id and src:
                with self.lock:
                    existing = [i for i in self.items.values() if i["project"] == pid
                                and i["external_id"] == ext_id and i["external_source"] == src]
                if existing:
                    return FakeResp(409, {"error": "Issue with the same external id and external source already "
                                                   "exists", "id": existing[0]["id"]})
                threading.Event().wait(self.race_delay)  # окно гонки (не time.sleep: тесты его глушат): проверка уже прошла, вставки ещё нет
            with self.lock:
                item = self.add_item(pid, body["name"], **{k: v for k, v in body.items() if k != "name"})
            return FakeResp(201, item)
        return FakeResp(405, {"detail": "Method not allowed"})

    def _item(self, pid, iid, method, params, body):
        item = self.items.get(iid)
        if not item or item["project"] != pid:
            return FakeResp(404, {"error": "The requested resource does not exist."})
        if method == "GET":
            fields = params.get("fields")
            if fields:
                return FakeResp(200, {k: v for k, v in item.items() if k in set(fields.split(","))})
            return FakeResp(200, item)
        if method == "PATCH":
            if body.get("external_id") or body.get("external_source"):
                src = body.get("external_source", item["external_source"])
                eid = body.get("external_id", item["external_id"])
                if any(i["id"] != iid and i["project"] == pid and i["external_id"] == eid
                       and i["external_source"] == src for i in self.items.values()):
                    return FakeResp(409, {"error": "exists"})
            item.update(body)
            return FakeResp(200, item)
        if method == "DELETE":
            del self.items[iid]
            return FakeResp(204)
        return FakeResp(405, {})

    def _rel(self, pid, iid, method, body):
        if iid not in self.items:
            return FakeResp(404, {"error": "not found"})
        if method == "GET":
            out = {t: [] for t in ("blocking", "blocked_by", "duplicate", "relates_to", "start_after",
                                   "start_before", "finish_after", "finish_before")}
            inv = {"blocked_by": "blocking", "start_before": "start_after", "finish_before": "finish_after"}
            for a, b, t in self.relations:
                if a == iid:
                    out[t].append({"issue_id": b, "project_id": self.items[b]["project"]})
                elif b == iid:
                    out[inv.get(t, t)].append({"issue_id": a, "project_id": self.items[a]["project"]})
            return FakeResp(200, out)
        if method == "POST":
            rtype = body["relation_type"]
            if rtype not in ("blocking", "blocked_by", "duplicate", "relates_to", "start_after", "start_before",
                             "finish_after", "finish_before"):
                return FakeResp(400, {"relation_type": [f'"{rtype}" is not a valid choice.']})
            created = []
            for t in body["issues"]:
                if t not in self.items:
                    continue
                if rtype in REVERSE:
                    row = (t, iid, REVERSE[rtype])
                else:
                    row = (iid, t, rtype)
                if not any(r[0] == row[0] and r[1] == row[1] for r in self.relations):
                    self.relations.append(row)
                    created.append(row)
                elif row in self.relations:
                    created.append(row)  # тот же тип: refetch его вернёт
            return FakeResp(201, [{"id": "r"} for _ in created])
        return FakeResp(405, {"detail": "Method \"DELETE\" not allowed."})

    # --- подключение ---
    def install(self, monkeypatch) -> None:
        plane = self

        def fake_request(self_session, method, url, params=None, json=None, headers=None, timeout=None, **kw):
            data = json
            if data is None and kw.get("data"):
                data = __import__("json").loads(kw["data"])
            plane.kwargs_log.append({"method": method.upper(), **{k: v for k, v in kw.items() if k != "data"}})
            return plane.handle(method.upper(), url, params, data)

        from plane_project_os import http

        monkeypatch.setattr(http, "_raw_request", fake_request)
