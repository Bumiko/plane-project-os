"""task_upsert: дубли, гонки, потерянные ответы, 409, перезапуск — сценарии приёмки из ревью."""

import threading

import pytest

from plane_project_os import state
from plane_project_os.keys import ExtKey, KeyError_
from plane_project_os.upsert import Upserter, build_fields


def items_with_key(plane, pid, src, eid):
    return [i for i in plane.items.values() if i["project"] == pid and i["external_source"] == src
            and i["external_id"] == eid]


@pytest.fixture
def pid(plane):
    return plane.add_project("SBX")


def up(http_client):
    return Upserter(http_client)


def test_create_then_unchanged_then_update(plane, pid, http_client):
    key = ExtKey.of(pid, "repo", "f-1")
    r = up(http_client).run(key, build_fields(name="Первая", priority="high"))
    assert r["status"] == "created" and r["verified"]
    r = up(http_client).run(key, build_fields(name="Первая", priority="high"))
    assert r["status"] == "unchanged"
    r = up(http_client).run(key, build_fields(priority="low"))
    assert r["status"] == "updated" and r["verified"]
    item = items_with_key(plane, pid, "repo", "f-1")[0]
    assert item["priority"] == "low" and item["name"] == "Первая"  # имя не тронуто: передали только priority


@pytest.mark.parametrize("src,eid,proj", [("", "x", True), ("repo", "", True), ("repo", "x", False), (" ", "x", True)])
def test_incomplete_key_rejected(pid, src, eid, proj):
    with pytest.raises(KeyError_):
        ExtKey.of(pid if proj else "", src, eid)


def test_parallel_threads_make_one_item(plane, pid, http_client):
    """Без нашей блокировки фейк (как и настоящий Plane) создаёт дубли; с ней — ровно одна задача."""
    plane.race_delay = 0.05
    key = ExtKey.of(pid, "repo", "race")
    results = []

    def go():
        results.append(Upserter(http_client).run(key, build_fields(name="гонка")))

    threads = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(items_with_key(plane, pid, "repo", "race")) == 1
    assert sorted(r["status"] for r in results) == ["created"] + ["unchanged"] * 7


def test_fake_really_races_without_lock(plane, pid, http_client):
    """Контроль: сама гонка воспроизводится, если обойти блокировку (иначе тест выше ничего не доказывает)."""
    plane.race_delay = 0.05

    def raw():
        http_client.request("POST", f"/projects/{pid}/work-items/",
                            json={"name": "x", "external_source": "repo", "external_id": "raw"}, write=True)

    threads = [threading.Thread(target=raw) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(items_with_key(plane, pid, "repo", "raw")) > 1


def test_lost_response_after_create_is_reconciled(plane, pid, http_client):
    plane.fail_next[("POST", "/work-items/")] = "timeout_after"
    r = up(http_client).run(ExtKey.of(pid, "repo", "lost"), build_fields(name="потерянный ответ"))
    assert r["status"] == "created" and "сверкой" in r["note"]
    assert len(items_with_key(plane, pid, "repo", "lost")) == 1
    posts = [c for c in plane.calls if c[0] == "POST"]
    assert len(posts) == 1  # повторного POST не было


def test_lost_response_without_create_blocks_until_operator_release(plane, pid, http_client, capsys):
    from plane_project_os import admin

    key = ExtKey.of(pid, "repo", "unk")
    plane.fail_next[("POST", "/work-items/")] = "timeout_before"
    assert up(http_client).run(key, build_fields(name="?"))["status"] == "outcome_unknown"
    # «перезапуск»: новый Upserter, тот же журнал на диске — повторная запись заблокирована
    assert Upserter(http_client, state.OpLog()).run(key, build_fields(name="?"))["status"] == "outcome_unknown"
    assert len([c for c in plane.calls if c[0] == "POST"]) == 1
    # оператор не может снять свежую операцию: порог 10 минут, понизить нельзя
    assert admin.main(["release", pid, "repo", "unk"]) == 2
    real = admin.time.time
    admin.time.time = lambda: real() + 11 * 60
    try:
        assert admin.main(["release", pid, "repo", "unk"]) == 0
    finally:
        admin.time.time = real
    assert up(http_client).run(key, build_fields(name="?"))["status"] == "created"
    assert len(items_with_key(plane, pid, "repo", "unk")) == 1


def test_late_commit_never_duplicates(plane, pid, http_client):
    """Codex 🔴: POST прошёл проверку, ответ потерян, вставка случилась ПОСЛЕ всех сверок.
    Агент не может снять блокировку сам, поэтому второго POST нет; позже задача находится."""
    key = ExtKey.of(pid, "repo", "late-commit")
    plane.commit_delay = 0.3
    plane.fail_next[("POST", "/work-items/")] = "timeout_late_commit"
    assert up(http_client).run(key, build_fields(name="поздно"))["status"] == "outcome_unknown"
    assert up(http_client).run(key, build_fields(name="поздно"))["status"] == "outcome_unknown"
    [t.join() for t in plane.late]
    r = up(http_client).run(key, build_fields(name="поздно"))
    assert r["status"] == "unchanged"
    assert len(items_with_key(plane, pid, "repo", "late-commit")) == 1
    assert len([c for c in plane.calls if c[0] == "POST"]) == 1


def test_unknown_resolves_itself_if_item_appears(plane, pid, http_client):
    """Запоздалое завершение POST: задача появилась позже — следующая попытка её найдёт, без нового POST."""
    key = ExtKey.of(pid, "repo", "late")
    plane.fail_next[("POST", "/work-items/")] = "timeout_before"
    assert up(http_client).run(key, build_fields(name="поздно"))["status"] == "outcome_unknown"
    plane.add_item(pid, "поздно", external_source="repo", external_id="late")  # POST всё-таки дошёл
    r = up(http_client).run(key, build_fields(name="поздно"))
    assert r["status"] == "unchanged"
    assert len([c for c in plane.calls if c[0] == "POST"]) == 1


def test_5xx_on_create_is_outcome_unknown(plane, pid, http_client):
    plane.fail_next[("POST", "/work-items/")] = 500
    r = up(http_client).run(ExtKey.of(pid, "repo", "e500"), build_fields(name="x"))
    assert r["status"] == "outcome_unknown"


def test_429_on_create_leaves_no_pending_op(plane, pid, http_client):
    key = ExtKey.of(pid, "repo", "rl")
    plane.fail_next[("POST", "/work-items/")] = 429
    r = up(http_client).run(key, build_fields(name="x"))
    assert r["status"] == "rate_limited"
    assert state.OpLog().get(key.lock_name) is None
    assert up(http_client).run(key, build_fields(name="x"))["status"] == "created"


def test_409_with_other_id_is_ambiguous_and_no_patch(plane, pid, http_client, monkeypatch):
    """409 указывает на задачу, а перечитывание по ключу её не подтверждает → никакого PATCH."""
    from plane_project_os import upsert as mod

    key = ExtKey.of(pid, "repo", "amb")
    real = mod.find_by_key
    calls = {"n": 0}

    def fake_find(http, k):
        calls["n"] += 1
        if calls["n"] == 1:
            return "absent", None, "404"  # до POST задачи «нет»
        return "absent", None, "404"  # и после 409 тоже не находится

    monkeypatch.setattr(mod, "find_by_key", fake_find)
    plane.add_item(pid, "чужая", external_source="repo", external_id="amb")
    r = up(http_client).run(key, build_fields(name="моя", priority="urgent"))
    monkeypatch.setattr(mod, "find_by_key", real)
    assert r["status"] == "ambiguous"
    assert not [c for c in plane.calls if c[0] == "PATCH"]
    assert items_with_key(plane, pid, "repo", "amb")[0]["priority"] == "none"


def test_409_confirmed_applies_only_passed_fields(plane, pid, http_client, monkeypatch):
    from plane_project_os import upsert as mod

    existing = plane.add_item(pid, "старое имя", external_source="repo", external_id="c409", priority="low")
    real = mod.find_by_key
    first = {"done": False}

    def fake_find(http, k):
        if not first["done"]:
            first["done"] = True
            return "absent", None, "404"
        return real(http, k)

    monkeypatch.setattr(mod, "find_by_key", fake_find)
    r = up(http_client).run(ExtKey.of(pid, "repo", "c409"), build_fields(name="новое имя"))
    assert r["status"] == "updated"
    assert plane.items[existing["id"]]["name"] == "новое имя"
    assert plane.items[existing["id"]]["priority"] == "low"


def test_existing_duplicates_are_reported_not_touched(plane, pid, http_client):
    plane.add_item(pid, "d1", external_source="repo", external_id="dup")
    plane.add_item(pid, "d2", external_source="repo", external_id="dup")
    r = up(http_client).run(ExtKey.of(pid, "repo", "dup"), build_fields(name="x"))
    assert r["status"] == "ambiguous" and len(r["visible_ids_with_key"]) == 2
    assert not [c for c in plane.calls if c[0] in ("POST", "PATCH")]


def test_hidden_duplicate_blocks_write(plane, pid, http_client):
    """Codex 🔴: один дубль виден, второй в архиве; точный поиск даёт 500. Раньше код правил видимый."""
    plane.add_item(pid, "видимая", external_source="repo", external_id="hd", priority="low")
    plane.add_item(pid, "в архиве", external_source="repo", external_id="hd", hidden=True)
    r = up(http_client).run(ExtKey.of(pid, "repo", "hd"), build_fields(priority="urgent"))
    assert r["status"] == "ambiguous" and len(r["visible_ids_with_key"]) == 1
    assert not [c for c in plane.calls if c[0] in ("POST", "PATCH")]


def test_key_parts_with_separator_do_not_collide(plane, pid, http_client):
    """Codex 🔴: (a|b, c) и (a, b|c) делили строку журнала."""
    k1, k2 = ExtKey.of(pid, "a|b", "c"), ExtKey.of(pid, "a", "b|c")
    assert k1.lock_name != k2.lock_name
    plane.fail_next[("POST", "/work-items/")] = "timeout_before"
    assert up(http_client).run(k1, build_fields(name="1"))["status"] == "outcome_unknown"
    plane.add_item(pid, "2", external_source="a", external_id="b|c")
    assert up(http_client).run(k2, build_fields(name="2"))["status"] == "unchanged"
    assert up(http_client).run(k1, build_fields(name="1"))["status"] == "outcome_unknown"


def test_deleted_item_is_not_silently_recreated(plane, pid, http_client):
    """Codex 🟡: создали → удалили в Plane → повтор с тем же ключом не должен воссоздавать молча."""
    key = ExtKey.of(pid, "repo", "del")
    r = up(http_client).run(key, build_fields(name="x"))
    del plane.items[r["item"]["id"]]
    r2 = up(http_client).run(key, build_fields(name="x"))
    assert r2["status"] == "conflict" and "удалена" in r2["reason"]
    assert len([c for c in plane.calls if c[0] == "POST"]) == 1


def test_failed_check_read_does_not_hide_write(plane, pid, http_client, monkeypatch):
    """Codex 🟡: сбой контрольного GET после успешного POST не должен превращаться в rate_limited."""
    from plane_project_os.http import RateLimited

    u = up(http_client)
    monkeypatch.setattr(u, "_get", lambda key, item_id: (_ for _ in ()).throw(RateLimited(5)))
    r = u.run(ExtKey.of(pid, "repo", "unv"), build_fields(name="x"))
    assert r["status"] == "created_unverified" and r["written"] is True and r["item_id"]


def test_description_is_verified(plane, pid, http_client):
    r = up(http_client).run(ExtKey.of(pid, "repo", "desc"), build_fields(name="x", description="текст"))
    assert not r["unchecked_fields"] and "description_html" in r["checked_fields"]
    assert len(r["text_sha256"]) == 64 and r["verified"]


def test_null_string_clears_parent(plane, pid, http_client):
    key = ExtKey.of(pid, "repo", "par")
    parent = plane.add_item(pid, "родитель")
    up(http_client).run(key, build_fields(name="x", parent=parent["id"]))
    r = up(http_client).run(key, build_fields(parent="null"))
    assert r["status"] == "updated" and r["verified"] and r["item"]["parent"] is None


def test_403_surfaces_as_error(plane, pid, http_client):
    from plane_project_os.http import PlaneHTTPError

    plane.fail_next[("POST", "/work-items/")] = 403
    with pytest.raises(PlaneHTTPError):
        up(http_client).run(ExtKey.of(pid, "repo", "forbidden"), build_fields(name="x"))
    assert state.OpLog().get(ExtKey.of(pid, "repo", "forbidden").lock_name) is None


def test_create_requires_name(plane, pid, http_client):
    r = up(http_client).run(ExtKey.of(pid, "repo", "noname"), build_fields(priority="high"))
    assert r["status"] == "invalid"


# --- раунд 2 Codex ---

def test_late_patch_blocks_next_writer(plane, pid, http_client, monkeypatch):
    """🔴: PATCH принят, ответ потерян, фиксация позже. Следующий писатель не должен получить
    ложное «updated, verified», которое поздний PATCH потом затрёт."""
    key = ExtKey.of(pid, "repo", "late-patch")
    iid = up(http_client).run(key, build_fields(name="x", priority="low"))["item"]["id"]
    plane.commit_delay = 0.3
    plane.fail_next[("PATCH", f"/work-items/{iid}/")] = "timeout_late_commit"
    r1 = up(http_client).run(key, build_fields(priority="high"))
    assert r1["status"] == "update_outcome_unknown"
    r2 = up(http_client).run(key, build_fields(priority="urgent"))
    assert r2["status"] == "busy" and r2["written"] is False
    [t.join() for t in plane.late]
    assert plane.items[iid]["priority"] == "high"  # поздняя фиксация первой правки
    monkeypatch.setattr(state, "UNCERTAIN_WINDOW", 0)  # окно истекло
    r3 = up(http_client).run(key, build_fields(priority="urgent"))
    assert r3["status"] == "updated" and r3["verified"] and plane.items[iid]["priority"] == "urgent"


def test_late_patch_blocks_gate_writers_too(mcp, plane, http_client):
    import json as _json

    from test_catalog_gate import call

    pid = plane.add_project("SBX2")
    iid = plane.add_item(pid, "x")["id"]
    plane.fail_next[("PATCH", f"/work-items/{iid}/")] = "timeout_after"
    call(mcp, "workitem", {"action": "update", "project_id": pid, "workitem_id": iid, "priority": "high"})
    is_error, text = call(mcp, "workitem", {"action": "manage_label", "project_id": pid, "workitem_id": iid,
                                            "add_label_id": plane.labels[pid][0]["id"]})
    assert is_error and _json.loads(text[text.index("{"):])["error"] == "busy"


def test_imported_item_lost_update_then_deleted_is_not_recreated(plane, pid, http_client, monkeypatch):
    """🔴: задача существовала до нас (нет записи в журнале) → ответ на PATCH потерян → задачу удалили →
    повтор. Раньше получался POST и «created»; теперь журнал привязал ключ к ID при первом обнаружении."""
    imported = plane.add_item(pid, "старая", external_source="repo", external_id="imp")
    plane.fail_next[("PATCH", f"/work-items/{imported['id']}/")] = "timeout_after"
    assert up(http_client).run(ExtKey.of(pid, "repo", "imp"), build_fields(name="новая"))["status"] == \
        "update_outcome_unknown"
    del plane.items[imported["id"]]
    monkeypatch.setattr(state, "UNCERTAIN_WINDOW", 0)
    r = Upserter(http_client, state.OpLog()).run(ExtKey.of(pid, "repo", "imp"), build_fields(name="новая"))
    assert r["status"] == "conflict" and "удалена" in r["reason"]
    assert not [c for c in plane.calls if c[0] == "POST"]


def test_key_moved_to_other_item_is_conflict(plane, pid, http_client):
    """🔴: журнал знает A, а ключ теперь у B — никакого PATCH, связь с A сохраняется."""
    key = ExtKey.of(pid, "repo", "swap")
    a = up(http_client).run(key, build_fields(name="A"))["item"]["id"]
    del plane.items[a]
    b = plane.add_item(pid, "B", external_source="repo", external_id="swap", priority="low")
    r = up(http_client).run(key, build_fields(priority="urgent"))
    assert r["status"] == "conflict" and r["known_item_id"] == a and r["found_item_id"] == b["id"]
    assert not [c for c in plane.calls if c[0] == "PATCH"]
    assert state.OpLog().get(key.lock_name).item_id == a


def test_admin_release_done_needs_flag_and_absolute_dir(plane, pid, http_client, monkeypatch):
    from plane_project_os import admin

    up(http_client).run(ExtKey.of(pid, "repo", "adm"), build_fields(name="x"))
    assert admin.main(["release", pid, "repo", "adm"]) == 2
    assert admin.main(["release", pid, "repo", "adm", "--done"]) == 0
    monkeypatch.setenv("PLANE_MCP_STATE_DIR", "relative/dir")
    assert admin.main(["show"]) == 3


def test_check_read_with_garbage_body(plane, pid, http_client):
    from plane_project_os.http import PlaneHTTPError

    key = ExtKey.of(pid, "repo", "garb")
    iid = up(http_client).run(key, build_fields(name="x"))["item"]["id"]
    plane.fail_next[("GET", f"/work-items/{iid}/")] = "text200"
    with pytest.raises(PlaneHTTPError):
        up(http_client)._get(key, iid)


def test_description_only_verified_and_idempotent(plane, pid, http_client):
    key = ExtKey.of(pid, "repo", "onlydesc")
    up(http_client).run(key, build_fields(name="x"))
    r = up(http_client).run(key, build_fields(description="только описание"))
    assert r["status"] == "updated" and r["verified"] and r["checked_fields"] == ["description_html"]
    assert up(http_client).run(key, build_fields(description="только описание"))["status"] == "unchanged"
