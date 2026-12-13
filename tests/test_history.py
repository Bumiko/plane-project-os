import pytest

from plane_project_os import documents, history, review
from plane_project_os.http import PlaneHTTPError
from plane_project_os.search import IncompleteError


def test_versions_and_undo(plane, http_client):
    h = http_client
    pid = plane.add_project("MCPTEST")
    a = documents.save(h, pid, "source/meeting", "Слова", "Собственник")
    meta = {"author": "Владелец", "reason": "пилот", "locator": "00:23", "group_id": "A"}
    one = documents.save(h, pid, "vision", "Цель A", source_ids=[a["id"]], change=meta)
    two = documents.save(h, pid, "vision", "Цель Б", source_ids=[a["id"]], change=meta,
                         expected_version=one["version"])
    assert two["revision"] == 2
    iid = one["id"]
    assert history.versions(h, pid, iid)["versions"][0]["fields"] == ["description_html"]
    assert "Цель A" in history.versions(h, pid, iid, 1)["versions"][0]["description_html"]
    assert len(history.versions(h, pid, a["id"], impact=True)["impact"]) == 2
    restored = review.restore(h, pid, iid, 1, 2, ["description_html"], meta)
    assert restored["verified"] and restored["revision"] == 3
    assert documents.read(h, pid, "vision")["text"].startswith("Цель A")
    assert review.restore(h, pid, iid, 1, 2, ["description_html"], meta)["status"] == "conflict"
    assert review.restore(h, pid, a["id"], 1, 2, ["description_html"], meta)["status"] == "conflict"
    assert history.versions(h, pid, iid)["latest"] == 3
    with pytest.raises(PlaneHTTPError):
        history.versions(h, plane.add_project("OTHER"), iid)
    with pytest.raises(ValueError):
        review.restore(h, pid, iid, 1, 3, ["external_id"], meta)


def test_daily_review(plane, http_client, monkeypatch):
    monkeypatch.setattr("plane_project_os.pages.inventory", lambda *_: [])
    h = http_client
    pid = plane.add_project("TEST")
    for n in range(52):
        plane.add_item(pid, f"Тест {n}")
    first = review.review(h, pid, "scan", "day")
    assert first["scanned"] == 52 and first["next_offset"] == 40
    assert len(review.review(h, pid, "page", run_id=first["run_id"], offset=40)["rows"]) == 12
    review.review(h, pid, "partial", run_id=first["run_id"], summary="не было доступа")
    second = review.review(h, pid, "scan", "night")
    assert second["since"] is None
    review.review(h, pid, "complete", run_id=second["run_id"], summary="всё проверено")
    assert review.review(h, pid, "partial", run_id=second["run_id"], summary="поздно")["status"] == "conflict"
    iid = second["rows"][0]["id"]
    plane.items[iid]["name"] = "Поменялось в UI"
    assert history.versions(h, pid, iid)["untracked_current"]
    third = review.review(h, pid, "scan", "day")
    assert third["since"] and "external_change" in third["rows"][0]["flags"]
    assert history.versions(h, pid, iid)["latest"] == 2
    plane.stuck_cursor = True
    with pytest.raises(IncompleteError):
        review.review(h, pid, "scan", "night")
    assert review.review(h, pid, "runs")["runs"][0]["status"] == "failed"
    assert not any(m != "GET" for m, _ in plane.calls)
