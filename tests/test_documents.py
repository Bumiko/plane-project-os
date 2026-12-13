import asyncio
import base64
import uuid

import pytest
import requests
from fastmcp import Client
from fakeplane import FakeResp

from plane_project_os import documents as docs, files, import_file
from plane_project_os.search import Search


def test_views_and_citation(plane, http_client):
    pid = plane.add_project("MCPTEST")
    body = "Протокол & смета\nСтроим <дом>"
    src = docs.save(http_client, pid, "source/call-1", body, "Встреча")
    assert src["verified"]
    assert docs.read(http_client, pid, src["key"])["text"] == body
    assert docs.save(http_client, pid, src["key"], body, "Встреча")["status"] == "unchanged"
    assert docs.save(http_client, pid, src["key"], "Иное", "Встреча")["status"] == "conflict"
    task = plane.add_item(pid, "Текущая", description_html="<p>Старый текст</p>")
    plane.add_item(pid, "Готово", state=plane.states[pid][3]["id"])
    ids = [src["id"]]
    for key in ("vision", "roadmap"):
        doc = docs.save(http_client, pid, key, "Исходный текст", source_ids=ids)
        assert doc["verified"]
        assert docs.read(http_client, pid, key)["links"] == [src["url"]]
        assert docs.save(http_client, pid, key, "Смена", expected_version=doc["version"])["status"] == "conflict"
        edit = docs.save(http_client, pid, key, "Новая цель", expected_version=doc["version"], source_ids=ids)
        assert edit["verified"] and edit["id"] == doc["id"]
        assert docs.save(http_client, pid, key, "Другая", expected_version=doc["version"], source_ids=ids)["status"] == "conflict"
    assert docs.cite(http_client, pid, task["id"], ids)["verified"]
    assert docs.cite(http_client, pid, task["id"], ids)["status"] == "unchanged"
    assert task["description_html"].count(src["url"]) == 1 and "Старый текст" in task["description_html"]
    search = Search(http_client)
    for view, expected in dict(current=1, archive=1, documents=3, vision=1, roadmap=1, sources=1, all=5).items():
        assert search.run(view=view)["count"] == expected
    assert search.run(view="current")["results"][0]["name"] == "Текущая"
    hit = search.run(view="sources", text="СМЕТА строим")["results"][0]
    assert hit["url"] == src["url"] and "<дом>" in hit["snippet"]
    assert search.run(text="старый", in_body=True)["count"] == 1
    page = search.run(view="documents", limit=1)
    with pytest.raises(ValueError):
        search.run(view="current", cursor=page["next_cursor"])
    assert search.run(view="documents", cursor=page["next_cursor"])["count"] == 2
    with pytest.raises(ValueError):
        docs.cite(http_client, pid, task["id"], [task["id"]])


def test_read_chunks(plane, http_client):
    pid = plane.add_project("MCPTEST")
    text = "Я" * 15000
    doc = docs.save(http_client, pid, "source/x", text, "Встреча")
    first = docs.read(http_client, pid, doc["key"])
    second = docs.read(http_client, pid, doc["key"], first["next_offset"])
    assert first["text"] + second["text"] == text and second["next_offset"] is None
    assert docs.read(http_client, pid, "vision")["status"] == "not_found"


@pytest.mark.parametrize("name,text,data", [
    ("../x.txt", "x", ""), ("secret.env", "x", ""), ("test.pdf", "", "bad"),
    ("note.md", "x", "YQ=="), ("bad.pdf", "", "YQ=="), ("x.txt", "", ""),
])
def test_invalid_file(name, text, data):
    with pytest.raises(ValueError):
        files.decode(name, text, data)


def test_import_client_mcp(tmp_path, plane, mcp, monkeypatch):
    pid = plane.add_project("MCPTEST")
    path = tmp_path / "Оригинал.md"
    path.write_text("Сроки и бюджет", encoding="utf-8")
    source, args = import_file.prepare(path, pid)
    assert source["text"] == "Сроки и бюджет" and base64.b64decode(args["data_base64"]) == path.read_bytes()
    original = plane.handle
    rows, uploads = [], []
    aid = str(uuid.uuid4())

    def fake(method, url, params=None, json_=None):
        if "/attachments/" not in url:
            return original(method, url, params, json_)
        if method == "GET":
            return FakeResp(200, rows)
        if method == "POST":
            rows.append({**json_, "id": aid, "attributes": json_})
            return FakeResp(200, dict(asset_id=aid, attachment=rows[-1],
                                      upload_data={"url": "https://test.invalid/upload", "fields": {}}))
        assert method == "PATCH" and json_["is_uploaded"]
        return FakeResp(204)

    def store(url, **kwargs):
        assert "headers" not in kwargs and not kwargs["allow_redirects"]
        uploads.append(kwargs["files"]["file"][1])
        return FakeResp(204)

    monkeypatch.setattr(plane, "handle", fake)
    monkeypatch.setattr(requests, "post", store)

    async def go():
        async with Client(mcp) as c:
            r = await import_file.send(c, source, args)
            assert r["attachment"]["verified"]
            assert (await import_file.send(c, source, args))["attachment"]["status"] == "unchanged"
            assert uploads == [path.read_bytes()]
            iid = r["source"]["id"]
            result = await c.call_tool("task_upsert", dict(project_id=pid, external_source=docs.DOC,
                                       external_id=source["key"], name="overwrite"))
            assert result.structured_content["status"] == "invalid"
            for action in ("update", "delete"):
                out = await c.call_tool("workitem", dict(project_id=pid, workitem_id=iid, action=action),
                                        raise_on_error=False)
                assert out.is_error and "protected_document" in str(out.content)
            assert iid in plane.items
            result = await c.call_tool("task_search", dict(view="sources", text="БЮДЖЕТ"))
            assert result.structured_content["count"] == 1

    asyncio.run(go())
