from uuid import uuid4

import pytest

from plane_project_os import pages
from plane_project_os.http import PlaneHTTP


PID = str(uuid4())
PAGE = str(uuid4())
HTTP = PlaneHTTP("https://example.org", "test-workspace", {"X-Api-Key": "fake"})


def test_create_is_native_with_stable_key(monkeypatch):
    called = []
    def send(payload):
        called.append(payload["args"])
        return dict(id=PAGE, project_id=PID, status="created", verified=True)
    monkeypatch.setattr(pages, "exchange", send)
    res = pages.dispatch(HTTP, dict(action="create", project_id=PID, name="План", description_html="<p>Цель</p>"))
    assert called[0]["external_id"] == "план"
    assert res["url"].endswith(f"/projects/{PID}/pages/{PAGE}/")


def test_read_scope(monkeypatch):
    reply = dict(status="ok", id=PAGE, project_id=PID, description_html="<p>Текст &amp; данные</p>")
    monkeypatch.setattr(pages, "exchange", lambda _: reply.copy())
    args = dict(action="retrieve", project_id=PID, page_id=PAGE)
    assert pages.dispatch(HTTP, args)["text"] == "Текст & данные"
    for key in ("id", "project_id"):
        old = reply[key]
        reply[key] = str(uuid4())
        assert pages.dispatch(HTTP, args) == {"status": "incomplete"}
        reply[key] = old


@pytest.mark.parametrize("args", [dict(action="list", per_page=101), dict(action="list", cursor="oops"),
    dict(action="cleanup_test"), dict(action="create", name="test"), dict(action="delete"),
    dict(action="retrieve", page_id=""), dict(action="create", name="x", description_html="x", access=2)])
def test_bad_request(args):
    with pytest.raises(ValueError):
        pages.dispatch(HTTP, {**args, "project_id": PID})


def test_do_not_retry_writes(monkeypatch):
    attempts = []
    def fail(payload):
        attempts.append(1)
        raise TimeoutError
    monkeypatch.setattr(pages, "exchange", fail)
    res = pages.dispatch(HTTP, dict(action="create", project_id=PID, name="План", description_html="<p>X</p>"))
    assert res["status"] == "outcome_unknown"
    assert attempts == [1]


def test_versions_restore_and_denied(monkeypatch):
    from plane_project_os import page_history
    row = dict(id=PAGE, project_id=PID, status="ok", description_html="<p>One</p>",
               updated_at="1", version="a"*64, name="Plan", attachments=[])
    calls = []

    def send(payload):
        args = payload["args"]
        calls.append(args["action"])
        if args["action"] == "retrieve":
            return row.copy()
        if args["expected_version"] != row["version"]:
            return dict(status="conflict", project_id=PID)
        old = row.copy()
        row.update(description_html=args["description_html"], updated_at=str(int(row["updated_at"])+1),
                   version=chr(ord(row["version"][0])+1)*64)
        return {**row, "status": "updated", "verified": True, "before": old}

    monkeypatch.setattr(pages, "exchange", send)
    edit = dict(reason="test", locator="minutes")
    assert pages.modify(HTTP, PID, PAGE, "a"*64, edit, "<p>Two</p>")["revision"] == 2
    assert pages.modify(HTTP, PID, PAGE, "a"*64, edit, "<p>Lost</p>")["status"] == "conflict"
    old = page_history.versions(HTTP, PID, PAGE, revision=1)
    assert old["description_html"] == "<p>One</p>" and old["action"] == "baseline"
    assert page_history.versions(HTTP, PID, PAGE, revision=2)["change"] == edit
    saved = page_history.restore(HTTP, PID, PAGE, 1, "b"*64, edit)
    assert saved["revision"] == 3 and row["description_html"] == "<p>One</p>"
    assert page_history.versions(HTTP, PID, PAGE)["versions"][0]["change"]["restored_from"] == 1
    monkeypatch.setattr(pages, "exchange", lambda _: {"project_id": PID, "status": "not_found_or_denied"})
    assert "description_html" not in page_history.versions(HTTP, PID, PAGE, revision=1)


@pytest.mark.parametrize("reason,version", [({}, "a"*64), ({"reason": "x"}, ""), ({"author":"x"}, "a"*64)])
def test_fail_closed(reason, version):
    with pytest.raises(ValueError):
        pages.modify(HTTP, PID, PAGE, version, reason, "<p>x</p>")


def test_pdf_metadata_and_paths(monkeypatch):
    import base64
    called = []
    def send(p):
        called.append(p["args"])
        return dict(status="uploaded", project_id=PID)
    monkeypatch.setattr(pages, "exchange", send)
    for name, body in [("x.pdf", b"bad"), ("../f.txt", b"text")]:
        with pytest.raises(ValueError):
            pages.attachment(HTTP, "upload", PID, PAGE, filename=name, expected_version="a"*64,
                             change={"reason":"test"}, data_base64=base64.b64encode(body).decode())
    assert not called
    pages.attachment(HTTP, "upload", PID, PAGE, filename="report.pdf", expected_version="a"*64,
                     change={"reason":"test"}, data_base64=base64.b64encode(b"%PDF-1.4").decode())
    assert called[0]["mime"] == "application/pdf"


def test_review_integrates_pages(plane, http_client, monkeypatch):
    from plane_project_os.review import review
    pid = plane.add_project("TEST")
    source_id = str(uuid4())
    url = f"https://example.org/test-workspace/projects/{pid}/pages/{source_id}/"
    plane.add_item(pid, "Task", description_html=f'<a href="{url}">Link</a>')
    rows = [dict(id=source_id, external_id="source/test", name="Example", url=url, links=[], updated_at="1"),
            dict(id=PAGE, external_id="vision", name="Vision", url=url.replace(source_id, PAGE),
                 links=[url], updated_at="1")]
    monkeypatch.setattr(pages, "inventory", lambda *_: rows)
    data = review(http_client, pid, "scan")
    assert data["missing"] == ["roadmap"] and data["page_count"] == 2
    assert data["rows"][0]["sources"] == [source_id]
    assert "unused_source" not in data["pages"][0]["flags"]


def test_inventory_fails_if_unavailable(monkeypatch):
    monkeypatch.setattr(pages, "exchange", lambda _: dict(status="error", project_id=PID))
    with pytest.raises(pages.IncompleteError):
        pages.inventory(HTTP, PID)
