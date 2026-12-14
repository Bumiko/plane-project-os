"""Versioned HTML, titles, evidence and file references. Plane page ACL is checked before every lookup."""
import hashlib
import json
import sqlite3

from . import history


def scope(http, pid, iid):
    return http.root, pid, iid


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS page_revisions (
        scope TEXT, pid TEXT, iid TEXT, rev INTEGER, version TEXT, stamp TEXT,
        action TEXT, meta TEXT, snapshot TEXT, changed TEXT,
        PRIMARY KEY(scope,pid,iid,rev), UNIQUE(scope,pid,iid,version))""")


def add(db, params, data, action, change):
    found = db.execute("SELECT rev FROM page_revisions WHERE scope=? AND pid=? AND iid=? AND version=?",
                       (*params, data["version"])).fetchone()
    if found:
        return found[0]
    last = db.execute("SELECT rev,changed FROM page_revisions WHERE scope=? AND pid=? AND iid=? ORDER BY rev DESC LIMIT 1",
                      params).fetchone()
    if last and data["updated_at"] < last["changed"]:
        return None
    rev = last["rev"] + 1 if last else 1
    fields = ("id", "name", "description_html", "version", "attachments", "updated_at", "native_revision")
    body = {k: data[k] for k in fields if k in data}
    body["content_sha256"] = hashlib.sha256(data["description_html"].encode("utf-8")).hexdigest()
    if action == "observed" and not last:
        action = "baseline"
    db.execute("INSERT INTO page_revisions VALUES (?,?,?,?,?,?,?,?,?,?)",
               (*params, rev, data["version"], history.now(), action, history.encode(change),
                history.encode(body), data["updated_at"]))
    return rev


def record(http, pid, out, args):
    before = out.pop("before", None)
    params = scope(http, pid, out["id"])
    try:
        with history.database() as db:
            init(db)
            db.execute("BEGIN IMMEDIATE")
            if before:
                out["previous_revision"] = add(db, params, before, "observed", {})
            write = out["status"] in ("created", "updated", "uploaded")
            change = dict(args.get("change") or {}) if write else {}
            kind = out["status"] if write else "observed"
            if write:
                change = history.stamped(change)
                if args.get("operation"):
                    change["append_receipt"] = args["operation"]
            if write and args.get("restore_revision"):
                change["restored_from"] = args["restore_revision"]
                kind = "restore"
            if write and out.get("attachment"):
                change["attachment_id"] = out["attachment"]["attachment_id"]
            out["revision"] = add(db, params, out, kind, change)
            if not out["revision"]:
                raise ValueError("concurrent write")
    except (sqlite3.Error, ValueError, OSError, KeyError):
        out["history_warning"] = "Version journal incomplete. Re-read instead of retrying writes."


def versions(http, project_id, page_id, revision=0, before=0, offset=0, impact=False):
    from . import pages
    from .documents import uid, CHUNK
    pid, iid = uid(project_id), uid(page_id)
    if min(revision, before, offset) < 0:
        raise ValueError("negative revision or offset")
    current = pages.dispatch(http, dict(action="retrieve", project_id=pid, page_id=iid))
    if current.get("status") != "ok":
        return current
    if current.get("history_warning"):
        return {"status": "incomplete", "reason": current["history_warning"]}
    params = scope(http, pid, iid)
    result = dict(status="ok", latest=current["revision"], version=current["version"], url=current["url"])
    with history.database() as db:
        if revision:
            row = db.execute("SELECT * FROM page_revisions WHERE scope=? AND pid=? AND iid=? AND rev=?",
                             (*params, revision)).fetchone()
            if not row:
                return {"status": "not_found"}
            snap = json.loads(row["snapshot"])
            html = snap.pop("description_html")
            # Old snapshots predate the separate content hash.
            snap.setdefault("content_sha256", hashlib.sha256(html.encode("utf-8")).hexdigest())
            if offset > len(html):
                raise ValueError("offset past end")
            return {**result, "snapshot": snap, "revision": revision, "action": row["action"],
                    "change": json.loads(row["meta"]), "description_html": html[offset:offset+CHUNK],
                    "next_offset": offset+CHUNK if len(html) > offset+CHUNK else None}
        rows = db.execute("SELECT rev,stamp,action,version,meta FROM page_revisions "
                          "WHERE scope=? AND pid=? AND iid=? AND (?=0 OR rev<?) ORDER BY rev DESC LIMIT 21",
                          (*params, before, before)).fetchall()
        result["versions"] = [dict(revision=r["rev"], at=r["stamp"], action=r["action"], version=r["version"],
                                   change=json.loads(r["meta"])) for r in rows[:20]]
        result["next_before"] = rows[19]["rev"] if len(rows) > 20 else None
    if impact:
        # Return only links that are currently visible to this account.
        entries = pages.inventory(http, pid)
        result["impact"] = [{"id": p["id"], "name": p["name"], "url": p["url"]} for p in entries
                            if current["url"].rstrip("/") in p["links"]]
    return result


def restore(http, project_id, page_id, revision, expected_version, change):
    from . import pages
    from .documents import uid
    pid, iid = uid(project_id), uid(page_id)
    if revision < 1:
        raise ValueError("positive revision required")
    current = pages.dispatch(http, dict(action="retrieve", project_id=pid, page_id=iid))
    if current.get("status") != "ok":
        return current
    if current.get("history_warning") or current["version"] != expected_version:
        return {"status": "conflict", "written": False}
    with history.database() as db:
        row = db.execute("SELECT snapshot FROM page_revisions WHERE scope=? AND pid=? AND iid=? AND rev=?",
                         (*scope(http, pid, iid), revision)).fetchone()
    if not row:
        return {"status": "not_found"}
    old = json.loads(row[0])
    return pages.modify(http, pid, iid, expected_version, change, old["description_html"], old["name"], revision)
