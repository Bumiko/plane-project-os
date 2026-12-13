"""Документы проекта через публичный API Plane. Файлы остаются в хранилище Plane."""
from __future__ import annotations

import hashlib
import re
from html import escape
from html.parser import HTMLParser
from uuid import UUID

from plane_project_os import state, history
from plane_project_os.http import PlaneHTTP, PlaneHTTPError, RateLimited
from plane_project_os.keys import ExtKey, Lookup, find_by_key
from plane_project_os.upsert import Upserter, item_lock_name

DOC = "project-os-doc"
TITLES = {"vision": "Видение", "roadmap": "Roadmap"}
MAX_TEXT = 400_000
CHUNK = 12000


class Content(HTMLParser):
    def __init__(self, html: str):
        super().__init__()
        self.parts = []
        self.links = []
        self.feed(html)
        self.close()
        self.text = "".join(self.parts).strip()

    def handle_starttag(self, tag, attrs):
        if tag == "br":
            self.parts.append("\n")
        if tag == "a" and (href := dict(attrs).get("href")):
            self.links.append(href)

    def handle_endtag(self, tag):
        if tag in ("p", "div", "li", "h1", "h2", "h3", "pre", "tr"):
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def uid(value):
    return str(UUID(value))


def doc_key(project_id, key):
    if key not in TITLES and not re.fullmatch(r"source/[\w.:-][\w.:-]{0,159}", key):
        raise ValueError("key = vision, roadmap или source/<постоянный ID без пробелов>")
    return ExtKey.of(uid(project_id), DOC, key)


def item_url(http, project_id, item_id):
    base = http.root.split("/api/v1/workspaces/")[0]
    return f"{base}/{http.workspace}/projects/{uid(project_id)}/issues/{uid(item_id)}/"


def get_item(http, project_id, item_id):
    path = f"/projects/{uid(project_id)}/work-items/{uid(item_id)}/"
    item = http.ok(http.get(path), "GET", path)
    if item.get("id") != item_id or item.get("project") != project_id:
        raise ValueError("Plane вернул другую карточку или проект")
    return item


def version(item):
    return hashlib.sha256((item["name"] + "\0" + (item.get("description_html") or "")).encode()).hexdigest()


def info(http, item):
    return {"id": item["id"], "name": item["name"], "key": item.get("external_id"),
            "url": item_url(http, item["project"], item["id"]), "version": version(item)}


def read(http: PlaneHTTP, project_id: str, key: str, offset: int = 0):
    k = doc_key(project_id, key)
    outcome, row, _ = find_by_key(http, k)
    if outcome != Lookup.FOUND:
        return {"status": "not_found" if outcome == Lookup.ABSENT else "ambiguous"}
    if "description_html" not in row:
        row = get_item(http, k.project_id, row["id"])
    content = Content(row.get("description_html") or "")
    if not 0 <= offset <= len(content.text):
        raise ValueError("offset вне текста")
    end = offset + CHUNK
    return {"status": "ok", **info(http, row), "text": content.text[offset:end], "links": content.links,
            "next_offset": end if end < len(content.text) else None, "length": len(content.text)}


def references(http, pid, ids):
    ids = list(dict.fromkeys(uid(i) for i in ids))
    if len(ids) > 10:
        raise ValueError("не более 10 источников за вызов")
    result = {}
    for iid in ids:
        item = get_item(http, pid, iid)
        if item.get("external_source") != DOC or not (item.get("external_id") or "").startswith("source/"):
            raise ValueError(f"{iid} не является источником проекта")
        result[item_url(http, pid, iid)] = item["name"]
    return result


def citations(refs):
    if not refs:
        return ""
    return "<p><strong>Источники</strong></p>" + "".join(
        f'<p><a href="{escape(url)}">{escape(name)}</a></p>' for url, name in refs.items())


def equivalent(item, name, html):
    a, b = Content(item.get("description_html") or ""), Content(html)
    return item["name"] == name and a.text == b.text and a.links == b.links


def save(http, project_id, key, text, title="", source_ids=None, expected_version="", change=None):
    k = doc_key(project_id, key)
    pid = k.project_id
    if not text.strip() or "\x00" in text or len(text) > MAX_TEXT:
        raise ValueError(f"нужен текст от 1 до {MAX_TEXT} символов без NUL")
    source = key.startswith("source/")
    if source and not title.strip():
        raise ValueError("источнику нужны дата или тема в title")
    if not source and title:
        raise ValueError("заголовки vision и roadmap задаются автоматически")
    name = "Источник · " + title.strip() if source else TITLES[key]
    if len(name) > 255:
        raise ValueError("слишком длинный заголовок")
    refs = references(http, pid, source_ids or [])
    body = escape(text.replace("\r\n", "\n").replace("\r", "\n")).replace("\n", "<br>")
    html = "<div><p>" + body + "</p>" + citations(refs) + "</div>"

    def check(item):
        if equivalent(item, name, html):
            return {"status": "unchanged", "verified": True, **info(http, item)}
        if source or not expected_version or expected_version != version(item):
            return {"status": "conflict", "written": False, **info(http, item),
                    "reason": "оригинал неизменяем" if source else "перечитайте документ и передайте expected_version"}
        old_links = Content(item.get("description_html") or "").links
        if old_links and source_ids is None:
            return {"status": "conflict", "written": False, "reason": "передайте полный список source_ids",
                    "links": old_links}

    # При обновлении пропавший документ не должен создаваться заново.
    fields = {"description_html": html}
    if not expected_version:
        fields["name"] = name
    result = Upserter(http, before_update=check, change=history.metadata(change, source_ids)).run(k, fields)
    if result["status"] not in ("created", "updated"):
        return result
    iid = result["item"]["id"]
    result.update(id=iid, url=item_url(http, pid, iid), verified=False)
    try:
        current = get_item(http, pid, iid)
    except (PlaneHTTPError, RateLimited, OSError):
        return {**result, "status": result["status"] + "_unverified", "written": True}
    ok = k.matches(current) and equivalent(current, name, html)
    return {"status": result["status"], **info(http, current), "written": True, "verified": ok,
            **{k: result[k] for k in ("revision", "history_warning") if k in result},
            "mismatch": {} if ok else {"document": "проверьте заголовок, текст и ссылки в Plane"}}


def cite(http, project_id, workitem_id, source_ids, change=None):
    meta = history.metadata(change, source_ids)
    pid, iid = uid(project_id), uid(workitem_id)
    refs = references(http, pid, source_ids)
    if not refs:
        raise ValueError("нужен хотя бы один источник")
    with state.locked(item_lock_name(iid)):
        if wait := state.item_uncertain(iid):
            return {"status": "busy", "retry_after": wait}
        item = get_item(http, pid, iid)
        if item.get("external_source") == DOC:
            raise ValueError("для документов укажите source_ids в document_save")
        before = item["description_html"] or ""
        history.record(http, item)
        parsed = Content(before)
        missing = {url: name for url, name in refs.items() if url not in parsed.links}
        if not missing:
            return {"status": "unchanged", "verified": True}
        path = f"/projects/{pid}/work-items/{iid}/"
        html = "<div>" + before + citations(missing) + "</div>"
        resp = http.request("PATCH", path, json={"description_html": html}, write=True)
        http.ok(resp, "PATCH", path)
        try:
            fresh = get_item(http, pid, iid)
            after = Content(fresh["description_html"])
        except (PlaneHTTPError, RateLimited, OSError):
            return {"status": "updated_unverified", "written": True, "verified": False}
        ok = after.text.startswith(parsed.text) and set(parsed.links + list(refs)) <= set(after.links)
        return {"status": "updated", "verified": ok, "added": list(missing), "written": True,
                **history.after(http, fresh, "cite", meta)}
