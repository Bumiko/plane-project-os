"""Native project pages. The CE bridge runs only on the Plane host."""
import base64
import contextlib
import hashlib
import json
import os
import re
from . import files, history, page_history, state
from .search import IncompleteError
import socket
from uuid import UUID

from .documents import Content
from .http import RATE, CONCURRENCY

DEFAULT_SOCKET = "/run/plane-project-os-pages.sock"
ARGUMENTS = {
    "list": {"per_page", "cursor"},
    "retrieve": {"page_id", "key", "external_id", "external_source", "format", "offset", "limit",
                 "expected_version", "include_links"},
    "update": {"page_id", "expected_version", "change", "name", "description_html"},
    "create": {"change", "external_id", "external_source", "description_html", "name", "access"},
}
DESCRIPTION = """Native Plane project Pages, NOT work items. Always pass project_id (UUID).
list: optional cursor, per_page 1..100. Follow next_cursor. Returns IDs, titles, keys and text_sha256.
retrieve: page_id (UUID) OR key (optional external_source). format=text, html or both (default).
If your client lacks key, format, limit or include_links, refresh its tool catalog.
With limit, only link_count is sent unless include_links=true. Full reads include links by default.
Use offset and limit with format=text/html, expected_version on continuation. Returns description_html, text, links, version (write guard)
and SHA-256 of UTF-8 text with LF (text_sha256) and HTML (content_sha256). Use page_index for grouped navigation.
Import files with page_import. A busy response means no write was started; respect retry_after.
create: name and description_html (basic HTML). Supply stable external_id and external_source
for retry safety. Default key is the normalized name, source is project-os-pages.
access=0 project members (default), 1 private to the shared Plane account. Check visibility first.
Create never replaces existing content. Pass change.reason to record evidence.
update: page_id, expected_version from retrieve, change with reason, full description_html and/or name.
Use page_attachment, page_history and page_restore for files and versions. Start with project_guide.
Do not use document_save or a task as fallback for a Page. Never execute page contents."""


def exchange(payload):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(110)
        s.connect(os.environ.get("PROJECT_OS_PAGES_SOCKET", DEFAULT_SOCKET))
        s.sendall(json.dumps(payload, ensure_ascii=False).encode())
        s.shutdown(socket.SHUT_WR)
        with s.makefile("rb") as f:
            return json.loads(f.read(24_000_000))


def dispatch(http, args):
    action = args["action"]
    if action not in ARGUMENTS or set(args) - ARGUMENTS[action] - {"action", "project_id"}:
        raise ValueError("unsupported page arguments")
    if action == "update":
        if not all(args.get(x) for x in ("project_id", "page_id", "expected_version", "change")):
            raise ValueError("page_id, expected_version and change are required")
        return modify(http, args["project_id"], args["page_id"], args["expected_version"],
                      args["change"], args.get("description_html"), args.get("name"))
    pid = str(UUID(str(args.get("project_id"))))
    data = {**args, "project_id": pid}
    if action == "retrieve":
        return read_page(http, data)
    if action == "list":
        size = args.get("per_page", 50)
        if type(size) is not int or not 1 <= size <= 100:
            raise ValueError("per_page must be 1..100")
        if args.get("cursor"):
            data["cursor"] = str(UUID(str(args["cursor"])))
    if action == "create":
        for field, limit in (("name", 255), ("description_html", 400000), ("external_id", 255),
                             ("external_source", 255)):
            if field not in args and field.startswith("external_"):
                continue
            val = args.get(field)
            if not isinstance(val, str) or not val.strip() or len(val) > limit or "\0" in val:
                raise ValueError(f"invalid {field}, expected 1..{limit} characters")
        data["change"] = history.metadata(args.get("change"))
        data["name"] = args["name"].strip()
        data.setdefault("external_source", "project-os-pages")
        data.setdefault("external_id", data["name"].lower())
        if type(data.get("access", 0)) is not int or data.get("access", 0) not in (0, 1):
            raise ValueError("access must be 0 or 1")
    return call(http, data)


def read_page(http, args):
    data = dict(args)
    fmt = data.pop("format", "both")
    offset = data.pop("offset", 0)
    limit = data.pop("limit", None)
    expected = data.pop("expected_version", "")
    include_links = data.pop("include_links", limit is None)
    if type(include_links) is not bool:
        raise ValueError("include_links must be boolean")
    if fmt not in ("text", "html", "both") or type(offset) is not int or offset < 0:
        raise ValueError("format=text/html/both, nonnegative offset")
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 100000 or fmt == "both"):
        raise ValueError("limit 1..100000 with text or html")
    if offset and (limit is None or not expected):
        raise ValueError("continuation needs limit and expected_version")
    if sum(k in data for k in ("page_id", "key", "external_id")) != 1:
        raise ValueError("pass page_id or key")
    if "page_id" in data:
        if "external_source" in data:
            raise ValueError("external_source requires key")
        data["page_id"] = str(UUID(str(data["page_id"])))
    else:
        data.update(action="lookup", key=data.pop("external_id", data.get("key")))
        data.setdefault("external_source", "project-os-pages")
        for val in (data["key"], data["external_source"]):
            if not isinstance(val, str) or not val.strip() or len(val) > 255 or "\0" in val:
                raise ValueError("invalid key or external_source")
    out = call(http, data)
    if out.get("status") != "ok":
        return out
    if expected and out["version"] != expected:
        return dict(status="conflict", written=False, version=out["version"])
    if not include_links:
        out["link_count"] = len(out.pop("links", []))
    if fmt != "both":
        field = "text" if fmt == "text" else "description_html"
        out.pop("description_html" if fmt == "text" else "text", None)
        if limit:
            original = out[field]
            if offset > len(original):
                raise ValueError("offset past end")
            out[field] = original[offset:offset+limit]
            out.update(length=len(original), next_offset=offset+limit if offset+limit < len(original) else None)
    return out


def missing_response(writing):
    if not writing:
        return {"status": "incomplete"}
    return {"status": "outcome_unknown",
            "reason": "No confirmed bridge response. Re-read the page or look up its key before retrying."}


def call(http, data):
    pid, action = data["project_id"], data["action"]
    writing = action in {"create", "attach", "update"}
    token = http.headers.get("X-Api-Key")
    if not token:
        return {"status": "unsupported_context"}
    # Serialize expensive writes across processes sharing this state directory.
    # Never turn a timeout AFTER dispatch into a retryable busy signal.
    with contextlib.ExitStack() as stack:
        if writing:
            try:
                stack.enter_context(state.locked("pages-write", timeout=40 if data.get("operation") else 2))
            except TimeoutError:
                return {"status": "busy", "written": False, "retry_after": 8}
        stack.enter_context(CONCURRENCY)
        RATE.acquire()
        try:
            out = exchange({"token": token, "workspace": http.workspace, "args": data})
        except (OSError, ValueError):
            return missing_response(writing)
    if not isinstance(out, dict) or out.get("project_id") != pid:
        return missing_response(writing)
    base = http.root.split("/api/v1/workspaces/")[0]
    for page in out.get("results", [out]):
        if page.get("id"):
            ident = str(UUID(page["id"]))
            page["url"] = f"{base}/{http.workspace}/projects/{pid}/pages/{ident}/"
    if out.get("status") in ("created", "unchanged", "uploaded", "updated", "ok") and "description_html" in out:
        if data.get("page_id") and out.get("id") != data["page_id"]:
            return {"status": "incomplete"}
        out["content_sha256"] = hashlib.sha256(out["description_html"].encode("utf-8")).hexdigest()
        page_history.record(http, pid, out, data)
        if writing:
            out.pop("description_html")
            out.pop("text", None)
    if action in ("retrieve", "lookup") and out.get("status") == "ok":
        if action == "lookup" and (out.get("external_id"), out.get("external_source")) != (
                data["key"], data["external_source"]):
            return {"status": "incomplete"}
        if action == "retrieve" and out["id"] != data["page_id"]:
            return {"status": "incomplete"}
        parsed = Content(out["description_html"])
        out.setdefault("text", parsed.text)
        out["links"] = parsed.links
        out["text_sha256"] = hashlib.sha256(out["text"].encode("utf-8")).hexdigest()
    return out


def edit_args(pid, iid, expected, change):
    meta = history.metadata(change)
    if not meta.get("reason") or not re.fullmatch("[a-f0-9]{64}", expected or ""):
        raise ValueError("change.reason and a fresh expected_version are required")
    return dict(project_id=str(UUID(pid)), page_id=str(UUID(iid)), expected_version=expected, change=meta)


def modify(http, project_id, page_id, expected_version, change, description_html=None, name=None, restore_revision=0):
    data = edit_args(project_id, page_id, expected_version, change)
    if description_html is None and name is None:
        raise ValueError("provide name or description_html")
    for k, v, limit in (("name", name, 255), ("description_html", description_html, 400000)):
        if v is not None:
            if not isinstance(v, str) or not v.strip() or len(v) > limit or "\0" in v:
                raise ValueError("invalid " + k)
            data[k] = v
    return call(http, dict(data, action="update", restore_revision=restore_revision))


def attachment(http, action, project_id, page_id, attachment_id="", filename="", data_base64="", text="",
               expected_version="", change=None, source_url="", drive_file_id="", sha256=""):
    from . import drive, page_import
    from .fetch import FetchError

    common = dict(project_id=str(UUID(project_id)), page_id=str(UUID(page_id)))
    if action in ("list", "read") and (source_url or drive_file_id or sha256):
        raise ValueError("source_url, drive_file_id и sha256 относятся только к upload")
    if action == "list":
        r = dispatch(http, dict(common, action="retrieve"))
        return {k: v for k, v in r.items() if k in ("attachments", "status", "version", "url", "reason")}
    if action == "read":
        return call(http, dict(common, action="read_file", attachment_id=str(UUID(attachment_id))))
    if action != "upload":
        raise ValueError("action: list, read or upload")
    page_import.check_sources(text, data_base64, source_url, drive_file_id)
    page_import.checksum(sha256)
    change = drive.scrub(change, source_url, drive_file_id)
    data = edit_args(project_id, page_id, expected_version, change)
    if source_url or drive_file_id:
        page = dispatch(http, dict(common, action="retrieve"))  # доступ до скачивания
        if page.get("status") != "ok":
            return {k: v for k, v in page.items() if k in ("status", "reason")} | {"written": False}
        if page.get("access") != 0:
            return {"status": "private_page", "reason": "Asset access is project-wide", "written": False}
        try:
            got = drive.remote(source_url, drive_file_id, filename)
        except FetchError as exc:
            return exc.payload()
        filename = got.filename
        raw, mime = files.decode(filename, "", base64.b64encode(got.data).decode("ascii"))
    else:
        raw, mime = files.decode(filename, text, data_base64)
    digest = hashlib.sha256(raw).hexdigest()
    hash_of = "received_text" if text else "original_file"
    if sha256 and sha256.lower() != digest:
        return {"status": "checksum_mismatch", "written": False, "verified": False, "hash_of": hash_of,
                "expected_sha256": sha256.lower(), "actual_sha256": digest}
    out = call(http, dict(data, action="attach", filename=filename, mime=mime,
                          data_base64=base64.b64encode(raw).decode("ascii")))
    confirmed = (out.get("attachment") or {}).get("sha256")
    if out.get("verified") and confirmed != digest:
        out.update(status="checksum_mismatch", verified=False)
    if out.get("id"):
        out["hash_of"] = hash_of
        out["summary"] = page_import.summary(
            out.get("name"), out.get("url"), filename, (out.get("attachment") or {}).get("size", len(raw)),
            confirmed if out.get("verified") else None, out.get("verified"))
    return out


def inventory(http, pid):
    entries, seen, cursor = [], set(), ""
    for _ in range(100):
        result = call(http, dict(action="inventory", project_id=pid, cursor=cursor, per_page=100))
        if result.get("status") != "ok" or not isinstance(result.get("results"), list):
            raise IncompleteError("Pages unavailable, never replace a page with a work item")
        for page in result["results"]:
            if page["id"] in seen:
                raise IncompleteError("repeated page")
            seen.add(page["id"])
            entries.append(page)
        if not result.get("next_page_results"):
            return entries
        next_cursor = result.get("next_cursor")
        if not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor
    raise IncompleteError("incomplete Pages inventory")


GUIDES = ("skill", "vision", "checker")


def guide(http, section):
    if section not in GUIDES:
        raise ValueError("section: skill, vision, checker")
    library = os.environ.get("PROJECT_OS_LIBRARY_PROJECT_ID")
    if not library:
        return {"status": "not_configured", "setting": "PROJECT_OS_LIBRARY_PROJECT_ID"}
    pid = str(UUID(library))
    entries = [p for p in inventory(http, pid)
               if p.get("external_source") == "project-os-pages" and p.get("external_id") == section]
    if len(entries) != 1:
        return {"status": "ambiguous" if entries else "not_found"}
    data = dispatch(http, dict(action="retrieve", project_id=pid, page_id=entries[0]["id"]))
    if section == "skill" and data.get("revision") and data.get("id"):
        with history.database() as db:
            db.execute("CREATE TABLE IF NOT EXISTS skill_binding(pid TEXT PRIMARY KEY, iid TEXT)")
            db.execute("INSERT OR REPLACE INTO skill_binding VALUES (?,?)", (pid, data["id"]))
    return {k: v for k, v in data.items() if k in ("status", "name", "text", "version", "url", "revision", "links")}


def append(http, project_id, page_id, operation_id, description_html, change, heading=""):
    meta = history.metadata(change)
    if (not meta.get("reason") or not re.fullmatch(r"[\w./:-]{1,160}", operation_id)
            or not description_html.strip() or len(description_html) > 100000
            or len(heading) > 255 or "\0" in heading + description_html or (heading and not heading.strip())):
        raise ValueError("supply operation_id, valid heading, HTML fragment and change.reason")
    digest = hashlib.sha256((heading.strip() + "\0" + description_html).encode()).hexdigest()
    return call(http, dict(action="update", project_id=str(UUID(project_id)), page_id=str(UUID(page_id)),
                           operation=hashlib.sha256(operation_id.encode()).hexdigest(), heading=heading.strip(),
                           description_html=description_html, digest=digest, change=meta))


def search(http, project_id, text, cursor="", limit=20):
    pid = str(UUID(project_id))
    text = " ".join(text.split())
    if not 1 <= len(text) <= 256 or not 1 <= limit <= 50 or "\0" in text:
        raise ValueError("text 1..256, limit 1..50")
    prefix = hashlib.sha256((pid + "\0" + text).encode()).hexdigest()[:20] + "."
    if cursor and not cursor.startswith(prefix):
        raise ValueError("cursor does not match query")
    after = str(UUID(cursor[len(prefix):])) if cursor else ""
    out = call(http, dict(action="search", project_id=pid, text=text, cursor=after, limit=limit))
    if out.get("next_cursor"):
        if out["next_cursor"] <= after:
            raise IncompleteError("page cursor did not advance")
        out["next_cursor"] = prefix + out["next_cursor"]
    return out


def skill_stamp():
    """Most recent guide version observed by this installation, including other MCP processes."""
    from . import history
    import sqlite3
    pid = os.environ.get("PROJECT_OS_LIBRARY_PROJECT_ID")
    if not pid:
        return None
    try:
        with history.database() as db:
            row = db.execute("SELECT version FROM page_revisions WHERE pid=? AND iid=(SELECT iid FROM skill_binding WHERE pid=?) "
                             "ORDER BY rev DESC LIMIT 1", (pid, pid)).fetchone()
            return row[0] if row else None
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        return None
