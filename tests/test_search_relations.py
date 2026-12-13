"""task_search (пагинация без пропусков и повторов) и адаптер связей (проверка обеих сторон)."""

import pytest

from plane_project_os.relations import create_relation, list_relations
from plane_project_os.search import CursorError, Search


@pytest.fixture
def world(plane):
    a = plane.add_project("AAA")
    b = plane.add_project("BBB")
    for i in range(137):
        plane.add_item(a, f"a{i}", priority="high" if i % 3 == 0 else "low")
    for i in range(41):
        plane.add_item(b, f"b{i}", priority="high" if i % 2 == 0 else "none",
                       labels=[f"{b}-l-bug"] if i % 5 == 0 else [])
    return a, b


def collect(http, limit, **flt):
    seen, cursor, pages = [], "", 0
    while True:
        r = Search(http).run(limit=limit, cursor=cursor, **flt)
        seen += [x["id"] for x in r["results"]]
        pages += 1
        cursor = r["next_cursor"]
        if not cursor:
            return seen, pages
        assert pages < 500


@pytest.mark.parametrize("limit", [1, 7, 30, 100])
def test_pages_union_equals_full_set(plane, world, http_client, limit):
    expected = {i["id"] for i in plane.items.values() if i["priority"] == "high"}
    got, _ = collect(http_client, limit, priorities=["high"])
    assert len(got) == len(set(got)), "повтор между страницами"
    assert set(got) == expected, "пропуск между страницами"


def test_label_by_name_and_project_filter(plane, world, http_client):
    _, b = world
    got, _ = collect(http_client, 10, labels=["BUG"], projects=["bbb"])
    assert set(got) == {i["id"] for i in plane.items.values() if f"{b}-l-bug" in i["labels"]}


def test_cursor_bound_to_filters(plane, world, http_client):
    r = Search(http_client).run(limit=5, priorities=["high"])
    with pytest.raises(CursorError):
        Search(http_client).run(limit=5, priorities=["low"], cursor=r["next_cursor"])


def test_rows_are_compact(plane, world, http_client):
    row = Search(http_client).run(limit=1, projects=["AAA"])["results"][0]
    assert row["ident"].startswith("AAA-") and row["group"] in {"backlog", "unstarted", "started"}
    assert "description_html" not in row


def test_bad_state_group(plane, world, http_client):
    with pytest.raises(ValueError):
        Search(http_client).run(state_groups=["done"])


# --- связи ---

@pytest.fixture
def trio(plane):
    pid = plane.add_project("REL")
    return pid, *(plane.add_item(pid, n)["id"] for n in ("x", "y", "z"))


def test_relation_created_and_seen_from_both_sides(plane, trio, http_client):
    pid, x, y, _ = trio
    r = create_relation(http_client, pid, x, "blocking", [y])
    assert r["status"] == "ok" and r["applied"] == [y]
    assert list_relations(http_client, pid, y)["blocked_by"][0]["issue_id"] == x
    again = create_relation(http_client, pid, x, "blocking", [y])
    assert again["status"] == "ok" and again["already_existed"] == [y]


def test_silently_dropped_relation_is_reported(plane, trio, http_client):
    """Plane молча отбрасывает вторую связь на ту же упорядоченную пару — мы обязаны это сказать."""
    pid, x, y, _ = trio
    assert create_relation(http_client, pid, x, "relates_to", [y])["status"] == "ok"
    r = create_relation(http_client, pid, x, "duplicate", [y])
    assert r["status"] == "not_applied"
    assert "relates_to" in r["not_applied"][0]["reason"]


def test_partial(plane, trio, http_client):
    pid, x, y, z = trio
    create_relation(http_client, pid, x, "relates_to", [y])
    r = create_relation(http_client, pid, x, "duplicate", [y, z])
    assert r["status"] == "partial" and r["applied"] == [z]


@pytest.mark.parametrize("rtype,targets,why", [
    ("depends_on", ["t"], "relation_type"),
    ("relates_to", [], "хотя бы один"),
    ("relates_to", [str(i) for i in range(11)], "не больше"),
])
def test_relation_input_checks(plane, trio, http_client, rtype, targets, why):
    pid, x, *_ = trio
    r = create_relation(http_client, pid, x, rtype, targets)
    assert r["status"] == "invalid" and why in r["reason"]
    assert not [c for c in plane.calls if c[0] == "POST"]


def test_missing_target_blocks_write(plane, trio, http_client):
    pid, x, y, _ = trio
    r = create_relation(http_client, pid, x, "relates_to", [y, "00000000-0000-0000-0000-000000000000"])
    assert r["status"] == "invalid" and r["missing"]
    assert not [c for c in plane.calls if c[0] == "POST"]


# --- находки Codex по поиску ---

def test_label_dictionary_beyond_first_page(plane, http_client):
    pid = plane.add_project("LBL")
    plane.labels[pid] = [{"id": f"{pid}-l{i}", "name": f"метка{i}"} for i in range(130)]
    item = plane.add_item(pid, "x", labels=[f"{pid}-l120"])
    r = Search(http_client).run(labels=["МЕТКА120"])
    assert [x["id"] for x in r["results"]] == [item["id"]]


def test_unknown_project_is_an_error(plane, world, http_client):
    with pytest.raises(ValueError, match="NOPE"):
        Search(http_client).run(projects=["AAA", "NOPE"])


@pytest.mark.parametrize("bad", [{"p": 0, "c": "", "o": -1}, {"p": 0, "c": "", "o": 10 ** 6}, {"p": 99, "c": "", "o": 0},
                                 {"p": "0", "c": "", "o": 0}])
def test_tampered_cursor_rejected(plane, world, http_client, bad):
    from plane_project_os import search

    first = Search(http_client).run(limit=5)
    h = search._dec(first["next_cursor"])["h"]
    with pytest.raises(CursorError):
        Search(http_client).run(limit=5, cursor=search._enc({**bad, "h": h}))
    with pytest.raises(CursorError):
        Search(http_client).run(limit=5, cursor=base64_of("[1,2]"))


def base64_of(text):
    import base64
    return base64.urlsafe_b64encode(text.encode()).decode()


def test_page_budget_returns_cursor_even_without_hits(plane, world, http_client, monkeypatch):
    from plane_project_os import search

    monkeypatch.setattr(search, "PAGE", 10)
    monkeypatch.setattr(search, "MAX_PAGES_PER_CALL", 3)
    r = Search(http_client).run(text="нет-такого")
    assert r["results"] == [] and r["pages_read"] == 3 and r["next_cursor"]
    got, pages = collect(http_client, 5, text="нет-такого")
    assert got == [] and pages > 1


def test_page_size_change_invalidates_cursor(plane, world, http_client, monkeypatch):
    from plane_project_os import search

    r = Search(http_client).run(limit=3)
    monkeypatch.setattr(search, "PAGE", 25)
    with pytest.raises(CursorError):
        Search(http_client).run(limit=3, cursor=r["next_cursor"])


@pytest.mark.parametrize("page", [7, 100])
def test_union_with_small_pages(plane, world, http_client, monkeypatch, page):
    from plane_project_os import search

    monkeypatch.setattr(search, "PAGE", page)
    monkeypatch.setattr(search, "MAX_PAGES_PER_CALL", 2)
    expected = {i["id"] for i in plane.items.values() if i["priority"] == "high"}
    got, _ = collect(http_client, 9, priorities=["high"])
    assert len(got) == len(set(got)) and set(got) == expected


def test_naive_updated_since(plane, world, http_client):
    r = Search(http_client).run(updated_since="2026-12-01", limit=1)
    assert r["count"] == 1


def test_relation_snapshot_and_lost_response(plane, trio, http_client, monkeypatch):
    """Codex 🟡: потерянный ответ — пауза и сверка; запись видна → applied."""
    from plane_project_os import relations

    monkeypatch.setattr(relations, "LOST_RESPONSE_WAIT", 0)
    pid, x, y, _ = trio
    plane.fail_next[("POST", "/relations/")] = "timeout_after"
    r = create_relation(http_client, pid, x, "relates_to", [y])
    assert r["status"] == "ok" and r["applied"] == [y] and "потерян" in r["note"]


def test_stuck_plane_cursor_is_an_error_not_a_silent_skip(plane, world, http_client, monkeypatch):
    from plane_project_os import search
    from plane_project_os.search import IncompleteError

    monkeypatch.setattr(search, "PAGE", 10)
    plane.stuck_cursor = True
    with pytest.raises(IncompleteError):
        Search(http_client).run(projects=["AAA"], limit=100)


def test_resume_offset_beyond_shrunk_page(plane, world, http_client, monkeypatch):
    from plane_project_os import search

    monkeypatch.setattr(search, "PAGE", 10)
    a, _ = world
    r = Search(http_client).run(projects=["AAA"], limit=8)
    pos = search._dec(r["next_cursor"])
    assert pos["o"] == 8
    for iid in [i["id"] for i in plane._visible(a)[5:]]:  # в проекте остаётся 5 задач < позиции 8
        del plane.items[iid]
    with pytest.raises(CursorError):
        Search(http_client).run(projects=["AAA"], limit=8, cursor=r["next_cursor"])
