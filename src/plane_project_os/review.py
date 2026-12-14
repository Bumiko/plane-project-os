"""Проверка проекта, журнал проходов и условное восстановление полей."""
import json
import uuid
from datetime import datetime, timedelta, timezone

from plane_project_os import documents, history, state
from plane_project_os.search import _all_pages, IncompleteError
from plane_project_os.upsert import item_lock_name, FIELDS
from plane_project_os.http import PlaneHTTPError, RateLimited


def restore(http, project_id, workitem_id, revision, expected_revision, fields, change):
    pid, iid = documents.uid(project_id), documents.uid(workitem_id)
    meta = history.metadata(change)
    if not meta.get("reason") or not fields or set(fields) - set(FIELDS):
        raise ValueError("нужны change.reason и список восстанавливаемых полей")
    with state.locked(item_lock_name(iid)):
        if wait := state.item_uncertain(iid):
            return {"status": "busy", "retry_after": wait}
        old = documents.get_item(http, pid, iid)
        if old.get("external_source") == documents.DOC and (old.get("external_id") or "").startswith("source/"):
            return {"status": "conflict", "reason": "исходный документ сохраняется без правок"}
        head = history.record(http, old)
        if expected_revision != head or not 1 <= revision < head:
            return {"status": "conflict", "latest": head, "written": False}
        with history.database() as db:
            row = db.execute("SELECT body FROM versions WHERE scope=? AND pid=? AND iid=? AND rev=?",
                             (http.root, pid, iid, revision)).fetchone()
        target = json.loads(row["body"])
        if any(target[k] != old.get(k) for k in ("external_id", "external_source")):
            return {"status": "conflict", "written": False, "reason": "изменился ключ карточки"}
        prior = history.snapshot(old)
        changes = {k: target[k] for k in fields if prior[k] != target[k]}
        if not changes:
            return {"status": "unchanged", "verified": True, "revision": head}
        path = f"/projects/{pid}/work-items/{iid}/"
        http.ok(http.request("PATCH", path, json=changes, write=True), "PATCH", path)
        try:
            fresh = documents.get_item(http, pid, iid)
        except (OSError, PlaneHTTPError, RateLimited):
            return {"status": "updated_unverified", "verified": False, "written": True}
        actual = history.snapshot(fresh)
        meta["restored_from"] = revision
        return {"status": "updated", "verified": all(actual[k] == v for k, v in changes.items()),
                "fields": sorted(changes), **history.after(http, fresh, "restore", meta)}


def _scan(http, pid, since):
    states = {s["id"]: s for s in _all_pages(http, f"/projects/{pid}/states/")}
    path = f"/projects/{pid}/work-items/"
    today = datetime.now(timezone(timedelta(hours=3))).date().isoformat()
    cursor, seen, items = None, set(), {}
    for _ in range(100):
        result = http.ok(http.get(path, fields=",".join((*history.FIELDS, "id", "project", "updated_at")),
                                  per_page=50, cursor=cursor, order_by="-created_at"), "GET", path)
        if not isinstance(result.get("results"), list) or "next_page_results" not in result:
            raise IncompleteError("неполный ответ Plane")
        for item in result["results"]:
            iid = item["id"]
            if item.get("project") != pid or iid in items or "description_html" not in item:
                raise IncompleteError("состав страницы изменился или отсутствует описание")
            rev = history.record(http, item)
            key = item.get("external_id") if item.get("external_source") == documents.DOC else None
            links = documents.Content(item.get("description_html") or "").links
            s = states.get(item.get("state"), {})
            closed = s.get("group") in ("completed", "cancelled")
            items[iid] = {"id": iid, "n": item["sequence_id"], "name": item["name"], "revision": rev,
                          "key": key, "closed": closed, "state": s.get("name"), "links": set(links),
                          "due": item.get("target_date"), "flags": []}
        if not result["next_page_results"]:
            if result.get("total_count") is not None and result["total_count"] != len(items):
                raise IncompleteError("не совпало количество карточек, повторите обзор")
            break
        cursor = result.get("next_cursor")
        if not cursor or cursor in seen:
            raise IncompleteError("курсор не продвигается")
        seen.add(cursor)
    else:
        raise IncompleteError("свыше 5000 карточек, неполная проверка")

    from . import pages
    native = pages.inventory(http, pid)
    sources = {documents.item_url(http, pid, i).rstrip("/"): i for i, r in items.items()
               if (r["key"] or "").startswith("source/")}
    sources.update({p["url"].rstrip("/"): p["id"] for p in native
                    if (p.get("external_id") or "").startswith("source/")})
    used, found = set(), set()
    for p in native:
        key = p.get("external_id") or ""
        name = p["name"].strip().lower()
        if not key:
            key = {"видение": "vision", "roadmap": "roadmap"}.get(name, "")
        p["key"] = key
        p["role"] = ("topic" if key.startswith("queue/") else "source" if key.startswith("source/") else
                     key if key in ("vision", "roadmap", "current", "queue", "rules", "limitations",
                                    "project-index") else "other")
        p["flags"] = []
        if key:
            found.add(key)
        if p.get("empty"):
            p["flags"].append("empty_page")
        if not since or p["updated_at"] >= since:
            p["flags"].append("changed" if since else "baseline")
        p["sources"] = sorted({sources[u.rstrip("/")] for u in p.pop("links") if u.rstrip("/") in sources})
        if key in documents.TITLES and not p["sources"]:
            p["flags"].append("no_source_link")
        if key not in ("project-index", "current") and p["role"] != "source":
            used.update(p["sources"])
    with history.database() as db:
        for iid, r in items.items():
            links = {u.rstrip("/") for u in r.pop("links")}
            r["sources"] = sorted(sources[url] for url in links if url in sources)
            used.update(r["sources"])
            row = db.execute("SELECT origin,at,meta FROM versions WHERE scope=? AND pid=? AND iid=? AND rev=?",
                             (http.root, pid, iid, r["revision"])).fetchone()
            meta = json.loads(row["meta"])
            if r["key"]:
                r["flags"].append("legacy_document")
            if not since or row["at"] >= since:
                r["flags"].append("baseline" if not since else "changed")
                if row["origin"] == "observed":
                    r["flags"].append("external_change")
                if row["origin"] not in ("observed", "baseline") and not meta.get("reason"):
                    r["flags"].append("missing_reason")
            if not r["closed"] and not r["key"] and r["due"] and r["due"] < today:
                r["flags"].append("overdue")
            if not r["sources"] and not (r["key"] or "").startswith("source/") and not r["closed"]:
                r["flags"].append("no_source_link")
            pending = set(meta.get("source_ids", [])) - set(r["sources"])
            if pending and not r["key"] and row["origin"] in ("created", "updated"):
                r["pending_links"] = sorted(pending & set(sources.values()))
                r["flags"].append("check_citations")
    for iid in set(sources.values()) - used:
        if iid in items:
            items[iid]["flags"].append("unused_source")
    for p in native:
        if p["id"] in sources.values() and p["id"] not in used:
            p["flags"].append("unused_source")
    active = [row for row in items.values() if not row["key"] and not row["closed"]]
    if len(active) > 4:
        for row in active:
            row["flags"].append("review_focus")
    return {"scanned": len(items), "missing": sorted(set(documents.TITLES) - found),
            "since": since, "rows": list(items.values()), "page_count": len(native), "pages": native}


def review(http, project_id, action, mode="manual", run_id="", summary="", offset=0):
    pid = documents.uid(project_id)
    if mode not in ("manual", "day", "night", "weekly") or offset < 0 or len(summary) > 8000:
        raise ValueError("проверьте mode, offset и длину summary")
    # Даже для старого отчёта заново проверяем доступ к проекту.
    if not any(p["id"] == pid for p in _all_pages(http, "/projects/")):
        raise ValueError("нет доступа к проекту")
    scope = (http.root, pid)
    sql = " FROM reviews WHERE scope=? AND pid=?"
    if action == "runs":
        with history.database() as db:
            rows = db.execute("SELECT run,mode,started,finished,status,summary" + sql +
                              " ORDER BY started DESC LIMIT 11 OFFSET ?", (*scope, offset)).fetchall()
        return {"status": "ok", "runs": [dict(x) for x in rows[:10]],
                "next_offset": offset+10 if len(rows)>10 else None}
    if action == "scan":
        if run_id or offset:
            raise ValueError("для продолжения используйте action=page")
        run_id = uuid.uuid4().hex
        with history.database() as db:
            last = db.execute("SELECT max(started)" + sql + " AND status='complete' AND mode!='manual'",
                              scope).fetchone()[0]
            db.execute("INSERT INTO reviews VALUES (?,?,?,?,?,?,?,?,?)",
                       (*scope, run_id, mode, history.now(), None, "scanning", "{}", ""))
        try:
            report = _scan(http, pid, last)
        except Exception:
            with history.database() as db:
                db.execute("UPDATE reviews SET status='failed',finished=? WHERE scope=? AND pid=? AND run=?",
                           (history.now(), *scope, run_id))
            raise
        with history.database() as db:
            db.execute("UPDATE reviews SET status='reviewing', report=? WHERE scope=? AND pid=? AND run=?",
                       (history.encode(report), *scope, run_id))
    with history.database() as db:
        row = db.execute("SELECT *" + sql + " AND run=?", (*scope, run_id)).fetchone()
        if not row:
            return {"status": "not_found"}
        if action in ("complete", "partial"):
            if not summary.strip():
                raise ValueError("нужен отчёт о результате")
            done = db.execute("UPDATE reviews SET status=?,finished=?,summary=? "
                              "WHERE scope=? AND pid=? AND run=? AND status='reviewing'",
                              (action, history.now(), summary.strip(), *scope, run_id))
            return {"status": action if done.rowcount else "conflict", "run_id": run_id}
        if action not in ("scan", "page"):
            raise ValueError("action: scan, page, complete, partial, runs")
        data = json.loads(row["report"])
        rows = data.pop("rows", [])
        if offset:
            data.pop("pages", None)
        return {"run_id": run_id, "status": row["status"], **data, "rows": rows[offset:offset+40],
                "next_offset": offset+40 if len(rows)>offset+40 else None}
