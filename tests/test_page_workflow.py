import asyncio
import base64
import hashlib
from types import SimpleNamespace
from uuid import uuid4

import pytest

from plane_project_os import import_file, page_import, page_index, pages
from plane_project_os.http import PlaneHTTP


PID = str(uuid4())
IID = str(uuid4())
CHANGE = {"reason": "test source"}
DATA = b"R&D\r\nA    B"
DIGEST = hashlib.sha256(DATA).hexdigest()
ENCODED = base64.b64encode(DATA).decode()
HTTP = PlaneHTTP("https://example.org", "test-workspace", {"X-Api-Key": "test"})


def test_index_groups_large_project_without_private_links(monkeypatch):
    rows = [
        dict(access=0, id=str(uuid4()), external_id=f"source/{i}", name=f"Meeting {i} & notes",
             url=f"https://example.org/{i}/")
        for i in range(110)
    ]
    rows.append(dict(access=1, external_id="source/hidden", name="Private", url="https://example.org/private"))
    rows.append(dict(access=0, external_id="vision", name="Vision", url="https://example.org/vision"))
    monkeypatch.setattr(pages, "inventory", lambda *_: rows)
    preview = page_index.index(HTTP, PID)
    html = preview["description_html"]
    assert preview["counts"]["Встречи"] == 110
    assert "Private" not in html and html.count("&amp; notes") == 110
    assert html.index("Vision") < html.index("Meeting")
    rows.append(dict(access=0, external_id="project-index", external_source="project-os-pages",
                     id=IID, version="a"*64, url="https://example.org/index"))
    assert page_index.index(HTTP, PID, "publish", "b"*64, CHANGE)["status"] == "conflict"


def test_reject_corrupted_bytes_before_plane_call():
    result = page_import.import_page(HTTP, PID, CHANGE, "file.txt", ENCODED, sha256="b"*64)
    assert result["status"] == "checksum_mismatch"
    assert result["written"] is False


@pytest.mark.parametrize("contents,checksum,status", [
    ("R&amp;D\nA    B", DIGEST, "uploaded"),
    ("R&amp;D\nA B", DIGEST, "conflict"),
    ("R&amp;D\nA    B", "0"*64, "checksum_mismatch"),
])
def test_import_checks_body_and_original(monkeypatch, contents, checksum, status):
    old = dict(id=IID, external_source="project-os-pages", external_id="source/" + DIGEST,
               name="file.txt", access=0, version="a"*64, url="https://example.org/source")
    monkeypatch.setattr(pages, "inventory", lambda *_: [old])
    monkeypatch.setattr(pages, "dispatch", lambda *_: dict(
        old, status="ok", description_html=f"<pre><code>{contents}</code></pre>"))

    def attachment(http, action, pid, *args, **kwargs):
        assert pid == PID
        if action == "read":
            return dict(verified=True, filename="file.txt", sha256=DIGEST, data_base64=ENCODED)
        assert status != "conflict" and kwargs["data_base64"] == ENCODED
        return dict(status="uploaded", attachment={"sha256": checksum}, verified=True)

    monkeypatch.setattr(pages, "attachment", attachment)
    result = page_import.import_page(HTTP, PID, CHANGE, source_page_id=IID, attachment_id=str(uuid4()))
    assert result["status"] == status
    assert result["verified"] == (status == "uploaded")


def test_cli_rejects_mismatched_remote_hash(tmp_path):
    class FakeClient:
        async def call_tool(self, name, args):
            assert name == "page_import" and args["sha256"] == DIGEST
            assert args["data_base64"] == ENCODED and "transcript" not in args
            return SimpleNamespace(structured_content={"verified": True, "attachment": {"sha256": "0"*64}})

    path = tmp_path / "file.txt"
    path.write_bytes(DATA)
    source, file_args = import_file.prepare(path, PID)
    result = asyncio.run(import_file.send_page(FakeClient(), source, file_args))
    assert result["status"] == "checksum_mismatch" and not result["verified"]


def test_preparation_error_is_known_before_write(monkeypatch):
    from plane_project_os import state

    http = PlaneHTTP("https://example.org", "test-workspace", {"X-Api-Key": "dummy"})
    args = dict(action="create", project_id=PID, name="R&D", description_html="<p>x</p>")
    def fail(*args, **kwargs):
        raise TimeoutError
    with monkeypatch.context() as m:
        m.setattr(state, "locked", fail)
        assert pages.dispatch(http, args) == {"status": "busy", "written": False, "retry_after": 8}
    failure = dict(status="preparation_failed", written=False, project_id=PID)
    monkeypatch.setattr(pages, "exchange", lambda request: failure.copy())
    assert pages.dispatch(http, args) == failure


def test_import_reports_partial_write_when_attachment_busy(monkeypatch):
    monkeypatch.setattr(pages, "inventory", lambda *_: [])
    def dispatch(http, args):
        return dict(id=IID, verified=True, access=0, version="a"*64, name="file.txt",
                    external_id="source/" + DIGEST, external_source=page_import.SOURCE,
                    url="https://example.org/source", status="created" if args["action"] == "create" else "ok",
                    description_html="<pre><code>R&amp;D\nA    B</code></pre>")
    monkeypatch.setattr(pages, "dispatch", dispatch)
    monkeypatch.setattr(pages, "attachment", lambda *a, **kw: dict(status="busy", written=False, retry_after=8))
    result = page_import.import_page(HTTP, PID, CHANGE, "file.txt", ENCODED)
    assert result["written"] and result["page_created"] and not result["verified"]
    assert result["source"]["id"] == IID and result["retry_after"] == 8
