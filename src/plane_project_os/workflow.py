"""Compact start, safe previews and bounded execution for routine project work."""
import hashlib
import re
from html import escape
from uuid import UUID

from . import pages, documents, history, files, state
from .http import OutcomeUnknown, RateLimited, PlaneHTTPError
from .keys import ExtKey
from .upsert import Upserter, build_fields, item_lock_name
from .search import Search, _all_pages


def checksum(value):
    return hashlib.sha256(history.encode(value).encode()).hexdigest()


def warnings(text):
    # A hint for a human, never a proof of safe publication. Do not echo matches.
    signals = {
        "email": r"(?<![\w.])[\w.+-]{1,80}@[\w.-]{1,180}\.\w{2,24}",
        "ipv4": r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])",
        "phone": r"(?<!\w)(?:\+\d|[78])[ ()-]*(?:\d[ ()-]{0,3}){9,13}\d(?!\w)",
    }
    return [kind for kind, pattern in signals.items() if re.search(pattern, text)]


def write_check(text):
    return {"status": "review_visibility" if (flags := warnings(text)) else "ok",
            "warnings": flags, "written": False, "check_audience": True}


def tasks(http, pid, limit):
    data = Search(http).run(projects=[pid], view="current", limit=limit)
    rows = [dict(ident=row["ident"], name=row["name"][:140], state=row["state"],
                 url=documents.item_url(http, pid, row["id"])) for row in data["results"]]
    return rows, data.get("next_cursor")


def brief(http, project_id):
    pid = str(UUID(project_id))
    data = pages.call(http, dict(project_id=pid, action="brief"))
    if data.get("status") != "ok":
        return data
    refs, duplicate = {}, set()
    for row in data["results"]:
        key = row["external_id"]
        if key in refs:
            duplicate.add(key)
        refs[key] = {"url": row["url"], "excerpt": row["excerpt"]}
    for key in duplicate:
        del refs[key]
    rows, cursor = tasks(http, pid, 5)
    return dict(status="partial" if cursor or duplicate else "ok", pages=refs, ambiguous=sorted(duplicate),
                missing=[k for k in ("vision", "roadmap") if k not in refs],
                missing_summary=[k for k in ("vision", "roadmap") if not refs.get(k, {}).get("excerpt")],
                current=rows, next_task_cursor=cursor, over_focus_limit=len(rows) > 4,
                guide="project_guide(section='skill')")


def current(http, project_id, action, expected_version, change):
    pid = str(UUID(project_id))
    if action not in ("preview", "publish"):
        raise ValueError("preview or publish")
    rows, cursor = tasks(http, pid, 100)
    if cursor:
        return {"status": "incomplete", "written": False, "reason": "current view exceeds scan budget"}
    # Render only project work items. Avoid linking any private Page.
    body = "<p>Открытые задачи · снимок при публикации</p>"
    body += "".join('<p><a href="{}">{} · {}</a> — {}</p>'.format(
        escape(t["url"]), escape(t["ident"]), escape(t["name"]), escape(t["state"])) for t in rows)
    if not rows:
        body += "<p>Открытых задач нет</p>"
    candidates = [r for r in pages.inventory(http, pid) if r["external_id"] == "current"]
    old = candidates[0] if candidates else {}
    if len(candidates) > 1 or (old and (old["access"] != 0 or old["name"] != "Сейчас" or old["external_source"] != "project-os-pages")):
        return dict(status="conflict", written=False)
    if action == "preview":
        return dict(status="ok", description_html=body, version=old.get("version"), url=old.get("url"),
                    count=len(rows), warnings=warnings(body))
    if not history.metadata(change).get("reason"):
        raise ValueError("change.reason required")
    if old:
        if not expected_version or old["version"] != expected_version:
            return dict(status="conflict", written=False)
        return pages.modify(http, pid, old["id"], expected_version, change, body)
    if expected_version:
        return dict(status="conflict", written=False)
    return pages.dispatch(http, dict(project_id=pid, action="create", external_id="current",
                                     name="Сейчас", description_html=body, change=change))


def batch(http, project_id, records, change, action="preview", plan="", offset=0):
    pid = str(UUID(project_id))
    if not 1 <= len(records) <= 50 or not 0 <= offset < len(records) or action not in ("preview", "apply"):
        raise ValueError("1..50 records, valid offset and preview/apply required")
    meta = history.metadata(change)
    if not meta.get("reason"):
        raise ValueError("change.reason required")
    seen, jobs = set(), []
    allowed = {"name", "description", "description_html", "priority", "state", "start_date", "target_date"}
    for row in records:
        data = row.copy()
        if not all(isinstance(v, str) for v in data.values()):
            raise ValueError("record values must be strings")
        key = ExtKey.of(pid, data.pop("external_source", ""), data.pop("external_id", ""))
        if (key.source == documents.DOC or key in seen or not data or set(data) - allowed
                or not all(isinstance(v, str) and v.strip() for v in data.values())
                or ("description" in data and "description_html" in data)):
            raise ValueError("invalid task fields, protected or duplicate key")
        if "state" in data:
            data["state_id"] = str(UUID(data.pop("state")))
        seen.add(key)
        jobs.append((key, build_fields(**data)))
    stamp = checksum([pid, records, change])
    if action == "preview":
        return dict(status="preview", plan=stamp, written=False, count=len(jobs), warnings=warnings(history.encode(records)),
                    records=[dict(key=k.as_dict(), fields=sorted(f), may_create="name" in f) for k, f in jobs])
    if stamp != plan:
        return dict(status="conflict", written=False, reason="Preview this exact batch first")
    results = []
    for i in range(offset, min(offset + 3, len(jobs))):
        key, fields = jobs[i]
        try:
            row = Upserter(http, change=meta).run(key, fields)
        except RateLimited as error:
            row = dict(status="rate_limited", retry_after=error.retry_after)
        except TimeoutError:
            row = dict(status="busy", retry_after=8)
        except (OSError, OutcomeUnknown, PlaneHTTPError, ValueError):
            row = dict(status="outcome_unknown")
        results.append(dict(index=i, **row))
        if row.get("verified") is not True or row.get("history_warning"):
            return dict(status="stopped", results=results, inspect_index=i, next_offset=None)
    end = offset + len(results)
    return dict(status="partial" if end < len(records) else "complete", results=results,
                next_offset=end if end < len(records) else None, plan=stamp, verified=True)


def _cancel_target(states, current_id, linked, target_state_id, target_state_name):
    choices = sorted(({"id": s["id"], "name": s["name"]} for s in states if s["group"] == "cancelled"),
                     key=lambda v: (v["name"].casefold(), v["id"]))
    current = next((s for s in states if s["id"] == current_id), None)

    def conflict(code, reason):
        return dict(status="conflict", written=False, code=code, reason=reason, available_states=choices)

    if current and current["group"] == "cancelled" and linked:
        return dict(status="unchanged", written=False, verified=True,
                    target_state={"id": current["id"], "name": current["name"]})
    if not current or current["group"] not in ("backlog", "unstarted", "started"):
        return conflict("source_state_not_open", "Check the original card. Only open cards can be migrated.")
    if not choices:
        return conflict("no_cancelled_state", "This project has no state in the cancelled group.")
    if target_state_id and target_state_name:
        return conflict("two_selectors", "Pass target_state_id or target_state_name, not both.")
    if target_state_id:
        matches = [s for s in choices if s["id"] == target_state_id.strip()]
    elif target_state_name:
        matches = [s for s in choices if s["name"].strip().casefold() == target_state_name.strip().casefold()]
    else:
        matches = choices
    if not matches:
        return conflict("target_not_found", "Select a cancelled state from available_states in this project.")
    if len(matches) != 1:
        return conflict("ambiguous_target", "Choose target_state_id or a unique target_state_name from "
                        "available_states. Use the same target for preview and apply.")
    return dict(status="ready", target_state=matches[0])


def migrate(http, project_id, workitem_id, page_id, action="preview", plan="", change=None,
            target_state_id="", target_state_name=""):
    """Close only a matched legacy document. Keep its address, original body, history and files."""
    pid, iid, dest = map(documents.uid, (project_id, workitem_id, page_id))
    if action not in ("preview", "apply"):
        raise ValueError("preview or apply")
    path = f"/projects/{pid}/work-items/{iid}/"
    with state.locked(item_lock_name(iid)):
        if wait := state.item_uncertain(iid):
            return dict(status="busy", written=False, retry_after=wait)
        old = documents.get_item(http, pid, iid)
        if old.get("external_source") != documents.DOC or not old.get("external_id"):
            return dict(status="protected", written=False)
        page = pages.dispatch(http, dict(project_id=pid, action="retrieve", page_id=dest))
        if page.get("status") != "ok":
            return page
        if page.get("access") != 0:
            return dict(status="conflict", written=False, code="page_visibility",
                        reason="The destination Page must be visible to the project. Check its audience.")
        if page.get("external_id") != old["external_id"]:
            return dict(status="conflict", written=False, code="key_mismatch",
                        reason="The card and Page must have the same external_id.")
        if page.get("external_source") != "project-os-pages":
            return dict(status="conflict", written=False, code="source_mismatch",
                        reason="Check the destination Page external_source.")
        states = _all_pages(http, f"/projects/{pid}/states/")
        body = documents.Content(old.get("description_html") or "")
        selection = _cancel_target(states, old.get("state"), page["url"] in body.links,
                                   target_state_id, target_state_name)
        if selection["status"] != "ready":
            return dict(**selection, url=page["url"])
        target = selection["target_state"]
        files_path = path + "attachments/"
        attachments = http.ok(http.get(files_path), "GET", files_path)
        if not isinstance(attachments, list):
            return dict(status="incomplete", written=False)
        digests = {f.get("sha256") for f in page["attachments"] if f.get("url") in page["links"]}
        checks = dict(text=bool(body.text) and body.text == page["text"].strip(),
                      links=set(body.links) <= set(page["links"]),
                      files=all(a.get("external_source") == files.FILE_SOURCE and a.get("external_id")
                                and a["external_id"] in digests for a in attachments))
        stamp = checksum([pid, iid, old.get("state"), old.get("updated_at"), documents.version(old),
                          dest, page["version"], target, checks, sorted(a["id"] for a in attachments)])
        preview = dict(target_state=target, checks=checks, written=False, url=page["url"], task=documents.item_url(http, pid, iid))
        if not all(checks.values()):
            return dict(status="needs_review", **preview)
        if action == "preview":
            return dict(status="preview", plan=stamp, **preview)
        meta = history.metadata(change)
        if stamp != plan:
            return dict(status="conflict", code="stale_plan", **preview,
                        reason="Preview again. The card, Page, attachments or target may have changed.")
        if not meta.get("reason"):
            return dict(status="conflict", code="missing_reason", reason="Supply change.reason.", **preview)
        history.record(http, old)
        html = old["description_html"] + '<p><a href="' + escape(page["url"]) + '">Перенесено в Pages</a></p>'
        http.ok(http.request("PATCH", path, json=dict(state=target["id"], description_html=html),
                             write=True), "PATCH", path)
        try:
            fresh = documents.get_item(http, pid, iid)
        except (OSError, RateLimited, PlaneHTTPError):
            return dict(status="updated_unverified", written=True, verified=False)
        after = documents.Content(fresh["description_html"])
        ok = (fresh["state"] == target["id"] and after.text.startswith(body.text)
              and set(body.links + [page["url"]]) <= set(after.links))
        return dict(status="updated", written=True, verified=ok, url=page["url"], target_state=target,
                    **history.after(http, fresh, "migrate", {**meta, "page_id": dest, "target_state": target}))
