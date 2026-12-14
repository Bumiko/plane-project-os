import asyncio
import runpy
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastmcp import Client

from plane_project_os import pages, page_index, workflow, documents, upsert, history, review
from plane_project_os.http import PlaneHTTP, Response

pid = str(uuid4())
iid = str(uuid4())
change = {"reason": "test"}
helpers = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/pages/page_text.py"))


def test_page_text_search_past_100():
    rows = [SimpleNamespace(id=str(uuid4()), name=f"row{i}", external_id=f"source/{i}",
              description_html="<p>Find &amp; verify</p>" if i % 12 == 0 else "<p>Other</p>") for i in range(126)]
    scan = helpers["scan_text"]
    found = []
    while True:
        out = scan(rows, {"limit": 3, "text": "find & VERIFY"}, lambda x: {"id": x.id}, lambda x: "v", {})
        found.extend(x["id"] for x in out["results"])
        if not out["next_cursor"]:
            break
        rows = rows[out["scanned"]:]
    assert len(set(found)) == len(found) == 11


def test_scoped_cursor(monkeypatch):
    monkeypatch.setattr(pages, "call", lambda *a: {"next_cursor": iid, "results": []})
    cursor = pages.search(None, pid, "target")["next_cursor"]
    with pytest.raises(ValueError):
        pages.search(None, pid, "other", cursor)
    with pytest.raises(ValueError):
        pages.search(None, str(uuid4()), "target", cursor)


def test_compact_read(monkeypatch):
    monkeypatch.setattr(pages, "call", lambda h, data: dict(status="ok", text="abcdef", description_html="abc",
                                                             version="v"))
    args = dict(project_id=pid, action="retrieve", key="roadmap", format="text", limit=2)
    result = pages.dispatch(None, args)
    assert "description_html" not in result and result["text"] == "ab" and result["next_offset"] == 2
    assert pages.dispatch(None, dict(args, offset=2, expected_version="x"))["status"] == "conflict"
    assert pages.dispatch(None, dict(args, offset=2, expected_version="v"))["text"] == "cd"
    for extra in (dict(offset=1), dict(page_id=iid), dict(external_id="v"), dict(limit=-1)):
        with pytest.raises(ValueError):
            pages.dispatch(None, dict(args, **extra))


def test_queue_navigation_and_brief():
    assert page_index.section("queue/08", "Встречи") == "Очередь"
    topics = [{"name": "x", "external_id": f"queue/{i}"} for i in (1, 10, 2)]
    assert sorted(topics, key=page_index.natural) == [topics[0], topics[2], topics[1]]
    excerpt = helpers["brief_excerpt"]
    assert excerpt("<h2>Текущий этап</h2><p>Тест</p>", "roadmap") == "Тест"
    assert excerpt("<p>Unknown</p>", "vision") == ""


def test_current_and_brief_exclude_legacy_and_finished(monkeypatch, plane, http_client):
    project = plane.add_project("TEST")
    plane.add_item(project, "active")
    plane.add_item(project, "legacy", external_source=documents.DOC)
    plane.add_item(project, "done", state=project + "-s-completed")
    monkeypatch.setattr(pages, "inventory", lambda *_: [])
    monkeypatch.setattr(pages, "call", lambda *_: {"status": "ok", "results": []})
    result = workflow.brief(http_client, project)
    assert [t["name"] for t in result["current"]] == ["active"] and "vision" in result["missing"]
    result = workflow.current(http_client, project, "preview", "", None)
    assert result["count"] == 1 and "active" in result["description_html"]
    assert workflow.current(http_client, project, "publish", "stale", change)["status"] == "conflict"


def test_task_link_check():
    want = {"description_html": '<a href="https://example.com/a">test</a>'}
    got = {"description_html": '<a href="https://example.com/b">test</a>'}
    result = upsert._verdict("updated", got, want)
    assert not result["verified"] and "description_html" in result["mismatch"]
    assert "example.com" not in str(result)


def test_batch_and_replay(plane, http_client):
    project = plane.add_project("MCPTEST")
    args = [http_client, project, [dict(external_source="x", external_id=str(i), name="job") for i in range(4)], change]
    plan = workflow.batch(*args)["plan"]
    assert workflow.batch(*args, "apply", "wrong")["written"] is False and not plane.items
    assert workflow.batch(*args, "apply", plan)["next_offset"] == 3
    assert workflow.batch(*args, "apply", plan, 3)["status"] == "complete"
    assert len(plane.items) == 4
    assert workflow.batch(*args, "apply", plan)["results"][0]["status"] == "unchanged"
    args[2][-1]["external_source"] = documents.DOC
    with pytest.raises(ValueError):
        workflow.batch(*args)


def test_batch_stops(plane, http_client):
    project = plane.add_project("TEST")
    records = [dict(external_source="repo", external_id="no-task", priority="high"),
               dict(external_source="repo", external_id="2", name="task")]
    plan = workflow.batch(http_client, project, records, change)["plan"]
    result = workflow.batch(http_client, project, records, change, "apply", plan)
    assert result["status"] == "stopped" and result["inspect_index"] == 0 and not plane.items


def test_legacy_guard(plane, http_client, monkeypatch):
    project = plane.add_project("TEST")
    row = plane.add_item(project, "Legacy", external_source=documents.DOC, external_id="vision",
                         description_html="<p>Original</p>")
    dest = dict(status="ok", url="https://example.org/", external_source="project-os-pages", external_id="vision",
                text="changed", version="v", links=[], attachments=[], access=0)
    monkeypatch.setattr(pages, "dispatch", lambda *_: dest)
    orig = http_client.get
    monkeypatch.setattr(http_client, "get", lambda p, **kw: Response(200, []) if p.endswith("/attachments/")
                        else orig(p, **kw))
    pair = [http_client, project, row["id"], iid]
    assert workflow.migrate(*pair)["status"] == "needs_review"
    dest["text"] = "Original"
    plan = workflow.migrate(*pair)["plan"]
    dest["version"] = "new"
    assert workflow.migrate(*pair, "apply", plan, change)["status"] == "conflict"
    assert all(method == "GET" for method, _ in plane.calls)


def test_queue_links_are_evidence(plane, http_client, monkeypatch):
    project = plane.add_project("TEST")
    data = [dict(id=iid, external_id="source/x", url="https://example.org/source", name="test",
                 links=[], updated_at="2026"), dict(id=pid, external_id="queue/01", name="topic",
                 links=["https://example.org/source"], url="https://example.org/topic", updated_at="2026")]
    monkeypatch.setattr(pages, "inventory", lambda *_: data)
    result = review.review(http_client, project, "scan")
    assert "unused_source" not in result["pages"][0]["flags"]
    assert result["pages"][1]["role"] == "topic"


def test_private_warning_and_session_stamp(plane, mcp, http_client):
    project = plane.add_project("TEST")
    text = "a@example.com 192.0.2.1 +7 (000) 555-00-00"
    report = workflow.write_check(text)
    assert len(report["warnings"]) == 3 and "example" not in str(report)
    with pytest.raises(ValueError):
        history.metadata({"connection": "spoofed"})

    async def go():
        async with Client(mcp) as client:
            return (await client.call_tool("task_upsert", dict(project_id=project, name="Task",
                    external_source="test", external_id="1", description=text, change=change))).structured_content

    result = asyncio.run(go())
    assert result["visibility_warnings"] == report["warnings"]
    h = history.versions(http_client, project, result["item"]["id"])
    assert h["versions"][0]["change"]["connection"] == result["connection"]


def test_bad_append():
    with pytest.raises(ValueError):
        pages.append(None, pid, iid, " ", "abc", change)


def test_current_publish_guard_and_index(plane, http_client, monkeypatch):
    pid = plane.add_project("TEST")
    plane.add_item(pid, "R&D <current>")
    rows = []
    monkeypatch.setattr(pages, "inventory", lambda *_: rows)
    def save(_, data):
        assert "R&amp;D &lt;current&gt;" in data["description_html"]
        rows.append(dict(id=iid, access=0, name=data["name"], external_id=data["external_id"],
                         external_source="project-os-pages", version="x", url="https://example.org/current"))
        return {"status": "created", "verified": True}
    monkeypatch.setattr(pages, "dispatch", save)
    assert workflow.current(http_client, pid, "publish", "", change)["verified"]
    assert "https://example.org/current" in page_index.index(http_client, pid)["description_html"]
    assert workflow.current(http_client, pid, "publish", "", change)["status"] == "conflict"
    rows[0]["name"] = "Manual"
    assert workflow.current(http_client, pid, "publish", "x", change)["status"] == "conflict"


def test_write_action_classification():
    from plane_project_os.layer import _write
    for name, action in [("module", "manage_workitems"), ("member", "change_project_role"),
                         ("workitem_attachment", "upload_from_url"), ("project_current", "publish")]:
        assert _write(name, {"action": action})
    for action in ("preview", "list"):
        assert not _write("project_current", {"action": action})


def test_preview_rejects_duplicate_and_non_text_keys():
    bad = {"external_source": "test", "external_id": "duplicate", "name": "x"}
    with pytest.raises(ValueError):
        workflow.batch(None, pid, [bad, bad], change)
    with pytest.raises(ValueError):
        workflow.batch(None, pid, [dict(bad, external_id=55)], change)


def test_page_search_empty_segment_keeps_cursor():
    rows = [SimpleNamespace(id=str(uuid4()), name="Title", external_id=f"source/{i}",
                            description_html="<p>unrelated</p>") for i in range(201)]
    data = helpers["scan_text"](rows, {"limit": 5, "text": "absent"}, lambda x: {}, lambda x: "v", {})
    assert not data["results"] and data["next_cursor"] == rows[199].id


def test_cancelled_state_selection(plane, http_client, monkeypatch):
    project = plane.add_project("TEST")
    row = plane.add_item(project, "Legacy", external_source=documents.DOC, external_id="roadmap",
                         description_html="<p>Original</p>")
    dest = dict(status="ok", url="https://example.org/", external_source="project-os-pages",
                external_id="roadmap", text="Original", version="v", links=[], attachments=[], access=0)
    monkeypatch.setattr(pages, "dispatch", lambda *_: dest)
    orig = http_client.get
    monkeypatch.setattr(http_client, "get", lambda p, **kw: Response(200, []) if p.endswith("/attachments/")
                        else orig(p, **kw))
    pair = [http_client, project, row["id"], iid]
    states = plane.states[project]
    states[-1]["name"] = "Отменено"
    custom = dict(group="cancelled", id=str(uuid4()), name="Перенесено в документы")
    states.append(custom)
    conflict = workflow.migrate(*pair)
    assert conflict["code"] == "ambiguous_target" and len(conflict["available_states"]) == 2
    for kw in ({"target_state_id": states[0]["id"]}, {"target_state_name": "Перенесено"},
               {"target_state_id": custom["id"], "target_state_name": custom["name"]}):
        assert workflow.migrate(*pair, **kw)["status"] == "conflict"
    plan = workflow.migrate(*pair, target_state_name=" перенесено В ДОКУМЕНТЫ ")["plan"]
    states.reverse()
    wrong = workflow.migrate(*pair, "apply", plan, change, target_state_name="Отменено")
    assert wrong["code"] == "stale_plan" and not wrong["written"]
    assert all(method == "GET" for method, _ in plane.calls)
    done = workflow.migrate(*pair, "apply", plan, change, target_state_id=custom["id"])
    assert done["verified"] and row["state"] == custom["id"]
    assert workflow.migrate(*pair)["status"] == "unchanged"
    assert sum(method == "PATCH" for method, _ in plane.calls) == 1


def test_state_diagnostics():
    states = [dict(group="started", id="open", name="Open")]
    choose = workflow._cancel_target
    assert choose(states, "open", False, "", "")["code"] == "no_cancelled_state"
    states += [dict(group="cancelled", id=i, name="Moved") for i in ("x", "y")]
    assert choose(states, "open", False, "", "Moved")["code"] == "ambiguous_target"
    assert choose(states, "x", False, "", "")["code"] == "source_state_not_open"
    assert choose(states, "open", False, "y", "")["target_state"]["id"] == "y"


@pytest.mark.parametrize("fmt", ["text", "html"])
def test_slices_omit_all_links_by_default(monkeypatch, fmt):
    links = [f"https://example.org/{i}" for i in range(23)]
    monkeypatch.setattr(pages, "call", lambda *_: dict(status="ok", text="abcdef", description_html="<p>abcdef</p>",
                                                        links=links, version="v"))
    args = dict(project_id=pid, action="retrieve", key="roadmap", format=fmt)
    assert pages.dispatch(None, args)["links"] == links
    for offset in (0, 2):
        segment = dict(args, limit=2, offset=offset, expected_version="v")
        result = pages.dispatch(None, segment)
        assert result["link_count"] == 23 and "links" not in result
        assert pages.dispatch(None, dict(segment, include_links=True))["links"] == links
    with pytest.raises(ValueError):
        pages.dispatch(None, dict(args, include_links="false"))


@pytest.mark.parametrize(("html", "expected"), [
    ("<table><tr><th>Ждёт владельца</th></tr><tr><td>Тема 1</td></tr></table>"
     "<h2>Ждёт владельца</h2><ul><li><p>A</p></li><li><p>B</p></li></ul><p>Other</p>", "A\nB"),
    ("<p>Ждёт владельца</p><table><tr><td>Тема</td></tr></table>", ""),
    ("<h2>🔴 Что ждет владельца (2)</h2><p>A</p><p>B</p><h2>Темы</h2><p>Other</p>", "A\nB"),
    ("<p><strong>Ждёт владельца:</strong> Решение</p><p>Тема 1</p>", "Решение"),
    ("<h3>Waiting for owner</h3><h3>Topic</h3><p>Other</p>", ""),
    ("<p>Ждёт владельца</p><p>До раздела</p><h2>Ждёт владельца</h2><p>Список</p>", "Список"),
])
def test_owner_queue_excerpt(html, expected):
    assert helpers["brief_excerpt"](html, "queue") == expected

@pytest.mark.parametrize(("old", "new", "html", "mode"), [
    ("### Notes\n\n1. `Alpha`\n2. Beta", "Notes\nAlpha\n\nBeta", "<h3>Notes</h3><ol><li><code>Alpha</code></li><li>Beta</li></ol>", "markdown"),
    ("# A\n- **one**", "A one", "<h1>A</h1><ul><li><strong>one</strong></li></ul>", "markdown"),
    ("A  B\n C", "A B C", "<p>A B C</p>", "whitespace"),
    ("A -1.0", "A 1.0", "<p>A 1.0</p>", "different"),
    ("1. one\n3. two", "one two", "<ol><li>one</li><li>two</li></ol>", "different"),
    ("2026. Budget", "Budget", "<ol><li>Budget</li></ol>", "different"),
    ("a `tag`", "a tag", "<pre>a tag</pre>", "different"),
    ("x  y", "x y", "<pre>x y</pre>", "different"),
    ("A [docs](old)", "A docs", "<p>A docs</p>", "different"),
    ("ABC", "abc", "<p>abc</p>", "different"),
    ("AB C", "A BC", "<p>A BC</p>", "different"),
    ("", "", "<p></p>", "different"),
])
def test_migration_text(old, new, html, mode):
    result, diff = workflow.compare_text(old, dict(text=new, description_html=html))
    assert result == mode and bool(diff) == (mode == "different")


def test_migration_review_approval(plane, http_client, monkeypatch):
    project = plane.add_project("TEST")
    original = '<p>Old <a href="https://example.org/old">source</a></p>'
    row = plane.add_item(project, "Legacy", external_source=documents.DOC, external_id="vision",
                         description_html=original)
    dest = dict(status="ok", url="https://example.org/new", external_source="project-os-pages",
                external_id="vision", text="New " * 200, version="v", links=[], attachments=[], access=0)
    monkeypatch.setattr(pages, "dispatch", lambda *_: dest)
    orig = http_client.get
    attachments = []
    monkeypatch.setattr(http_client, "get", lambda p, **kw: Response(200, attachments) if p.endswith("/attachments/")
                        else orig(p, **kw))
    pair = [http_client, project, row["id"], iid]
    preview = workflow.migrate(*pair)
    assert preview["status"] == "needs_review" and preview["can_approve"]
    assert preview["differences"]["links"]["missing"] == 1
    assert len(preview["differences"]["text"]["page"]) <= 118
    plan = preview["plan"]
    assert not workflow.migrate(*pair, "apply", plan, change)["written"]
    assert workflow.migrate(*pair, "apply", plan, {}, approve_differences=True)["code"] == "missing_reason"
    dest["text"] = "Revised"
    assert workflow.migrate(*pair, "apply", plan, change, approve_differences=True)["code"] == "stale_plan"
    attachments.append(dict(id=iid, external_source="unknown"))
    blocked = workflow.migrate(*pair)
    assert not blocked["can_approve"]
    assert not workflow.migrate(*pair, "apply", blocked["plan"], change, approve_differences=True)["written"]
    attachments.clear()
    assert all(method == "GET" for method, _ in plane.calls)
    plan = workflow.migrate(*pair)["plan"]
    result = workflow.migrate(*pair, "apply", plan, change, approve_differences=True)
    assert result["verified"] and result["approved_differences"] == ["links", "text"]
    assert row["description_html"].startswith(original) and dest["text"] == "Revised"
    assert workflow.migrate(*pair, "apply", plan, change, approve_differences=True)["status"] == "unchanged"
    assert sum(method == "PATCH" for method, _ in plane.calls) == 1

def test_table_cells_and_link_targets():
    card = "## Costs\n\n---\n| A | B |\n|---|---|\n| first word | last |\n[ok](https://example.org/a)"
    page = dict(text="Costs A B first word last ok", description_html=(
        "<h2>Costs</h2><table><tr><th>A</th><th>B</th></tr>"
        "<tr><td>first word</td><td>last</td></tr></table><a href='https://example.org/a'>ok</a>"))
    assert workflow.compare_text(card, page)[0] == "markdown"
    for altered in (card.replace("first word |", "first | word"), card.replace("org/a", "org/b")):
        assert workflow.compare_text(altered, page)[0] == "different"


def test_fenced_literal():
    page = dict(text="Demo one  two", description_html="<h1>Demo</h1><pre><code>one  two</code></pre>")
    card = "# Demo\n```txt\none  two\n```"
    assert workflow.compare_text(card, page)[0] == "markdown"
    assert workflow.compare_text(card.replace("  ", " "), page)[0] == "different"
