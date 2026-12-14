"""История наблюдаемых состояний карточек. Отдельная БД, журнал upsert не изменяется."""
from __future__ import annotations

from contextvars import ContextVar
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from plane_project_os import state

FIELDS = ("name", "description_html", "priority", "state", "labels", "assignees", "parent",
          "start_date", "target_date", "external_source", "external_id", "sequence_id")
CHUNK = 12000


connection = ContextVar("mcp_connection", default="")


def stamped(meta):
    return {**(meta or {}), "connection": connection.get()} if connection.get() else (meta or {})


def now():
    return datetime.now(timezone.utc).isoformat()


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


@contextmanager
def database():
    path = Path(os.getenv("PLANE_MCP_HISTORY_DIR") or state.state_dir() / "history")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(path / "history.sqlite3", timeout=10)
    db.row_factory = sqlite3.Row
    try:
        with db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS versions(
                scope TEXT, pid TEXT, iid TEXT, rev INTEGER, at TEXT, origin TEXT,
                meta TEXT, body TEXT, updated TEXT, PRIMARY KEY(scope,pid,iid,rev));
            CREATE TABLE IF NOT EXISTS reviews(
                scope TEXT, pid TEXT, run TEXT, mode TEXT, started TEXT, finished TEXT,
                status TEXT, report TEXT, summary TEXT, PRIMARY KEY(scope,pid,run));
            """)
            yield db
    finally:
        db.close()


def metadata(change=None, sources=None):
    if change is not None and not isinstance(change, dict):
        raise ValueError("change должен быть объектом")
    result = {}
    for key, value in (change or {}).items():
        if key not in ("reason", "author", "agent", "locator", "group_id", "stage", "plan_version", "kind"):
            raise ValueError("неизвестное поле change: " + key)
        if not isinstance(value, str) or len(value) > 800:
            raise ValueError("поля change — строки до 800 символов")
        if value.strip():
            result[key] = value.strip()
    if sources:
        result["source_ids"] = list(dict.fromkeys(str(UUID(s)) for s in sources))
    return result


def snapshot(item):
    data = {k: item.get(k) for k in FIELDS}
    for k in ("labels", "assignees"):
        data[k] = sorted(data[k] or [])
    data["description_html"] = data["description_html"] or ""
    return data


def record(http, item, origin="observed", meta=None):
    pid, iid = item["project"], item["id"]
    params = (http.root, pid, iid)
    body = encode(snapshot(item))
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT rev,body,updated FROM versions WHERE scope=? AND pid=? AND iid=? "
                              "ORDER BY rev DESC LIMIT 1", params).fetchone()
        if previous and previous["body"] == body:
            return previous["rev"]
        if previous and origin == "observed" and item.get("updated_at") and previous["updated"]:
            if item["updated_at"] < previous["updated"]:
                return previous["rev"]
        rev = previous["rev"] + 1 if previous else 1
        if not previous and origin == "observed":
            origin = "baseline"
        db.execute("INSERT INTO versions VALUES (?,?,?,?,?,?,?,?,?)",
                   (*params, rev, now(), origin, encode(stamped(meta) if origin not in ("observed", "baseline") else meta or {}), body, item.get("updated_at")))
        return rev


def after(http, item, origin, meta=None):
    """После записи не предлагать повтор, если локальная фиксация сорвалась."""
    try:
        return {"revision": record(http, item, origin, meta)}
    except (sqlite3.Error, OSError, KeyError, TypeError):
        return {"history_warning": "изменение принято, версия не записана. Не повторять запись, нужна сверка"}


def versions(http, project_id, workitem_id, revision=0, offset=0, before=0, impact=False):
    from plane_project_os.documents import get_item, uid

    pid, iid = uid(project_id), uid(workitem_id)
    # Проверяем право на конкретную карточку перед выдачей любой версии.
    current = get_item(http, pid, iid)
    if min(revision, offset, before) < 0:
        raise ValueError("отрицательное смещение или номер")
    params = (http.root, pid, iid)
    sql = "SELECT * FROM versions WHERE scope=? AND pid=? AND iid=? "
    with database() as db:
        if impact:
            records = db.execute(
                "SELECT iid,rev,at,meta FROM versions WHERE scope=? AND pid=? AND instr(meta,?) > 0 "
                "ORDER BY at DESC LIMIT 51 OFFSET ?", (http.root, pid, iid, offset)).fetchall()
            return {"status": "ok", "impact": [
                {"workitem_id": r["iid"], "revision": r["rev"], "at": r["at"],
                 "reason": json.loads(r["meta"]).get("reason")} for r in records[:50]
                if iid in json.loads(r["meta"]).get("source_ids", [])],
                "next_offset": offset+50 if len(records)>50 else None}
        head = db.execute(sql + "ORDER BY rev DESC LIMIT 1", params).fetchone()
        rows = db.execute(sql + "AND rev<=? ORDER BY rev DESC LIMIT 11",
                          (*params, revision or (before - 1 if before else 2**62))).fetchall()
    out = {"status": "ok", "workitem_id": iid, "latest": head["rev"] if head else 0,
           "untracked_current": not head or head["body"] != encode(snapshot(current))}
    if revision and (not rows or rows[0]["rev"] != revision):
        return {"status": "not_found"}
    entries = []
    for n, row in enumerate(rows[:1 if revision else 10]):
        new = json.loads(row["body"])
        prev = json.loads(rows[n+1]["body"]) if n+1 < len(rows) else {}
        entry = {"revision": row["rev"], "recorded": row["at"], "plane_updated": row["updated"],
                 "origin": row["origin"], "change": json.loads(row["meta"]),
                 "fields": [k for k in new if k not in prev or prev[k] != new[k]]}
        if revision:
            html = new.pop("description_html", "")
            if offset > len(html):
                raise ValueError("offset вне текста")
            entry.update(snapshot=new, description_html=html[offset:offset+CHUNK],
                         next_offset=offset+CHUNK if offset+CHUNK < len(html) else None)
        entries.append(entry)
    return {**out, "versions": entries, "next_before": rows[9]["rev"] if not revision and len(rows)>10 else None}
