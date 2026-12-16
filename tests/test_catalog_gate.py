"""Каталог и шлюз: что видят агенты и что происходит при вызове неподдерживаемого."""

import asyncio
import json

import pytest
from fastmcp import Client

from plane_mcp.tools.registry import RESOURCES
from plane_project_os import capabilities as caps

EXPECTED_TOOLS = {"cycle", "intake", "label", "member", "module", "project", "state", "task_search", "task_upsert",
                  "workitem", "workitem_activity", "workitem_attachment", "workitem_comment", "workitem_link",
                  "workitem_relation", "workspace", "document_save", "document_read", "document_attach", "task_cite",
                  "item_history", "item_restore", "project_review", "page", "page_edit", "page_history",
                  "page_restore", "project_guide", "page_attachment", "page_import", "page_index",
                  "page_search", "page_append", "project_brief", "project_current", "task_batch", "document_migrate", "write_check"}


def run(coro):
    return asyncio.run(coro)


def test_matrix_covers_upstream():
    """Каждое действие upstream разобрано в матрице или его инструмент скрыт целиком.

    Падает после обновления upstream, если появилось новое действие или инструмент: их надо
    проверить на CE и внести в матрицу (до этого шлюз их закрывает).
    """
    assert set(caps.OWN_TOOLS) == EXPECTED_TOOLS - set(caps.MATRIX)
    for mod in RESOURCES:
        if mod.NAME in caps.HIDDEN_TOOLS:
            assert mod.NAME not in caps.MATRIX
            continue
        assert mod.NAME in caps.MATRIX, f"новый инструмент upstream: {mod.NAME}"
        upstream = {a.name for a in mod.ACTIONS}
        assert upstream == set(caps.MATRIX[mod.NAME]), f"{mod.NAME}: расхождение действий {upstream ^ set(caps.MATRIX[mod.NAME])}"


def test_listing(mcp):
    async def go():
        async with Client(mcp) as c:
            return {t.name: t for t in await c.list_tools()}

    tools = run(go())
    assert set(tools) == EXPECTED_TOOLS
    for name, fields in (("page", {"key", "format", "limit", "include_links"}),
                         ("page_import", {"text", "source_url", "drive_file_id"}),
                         ("page_attachment", {"source_url", "drive_file_id", "sha256"}),
                         ("document_migrate", {"target_state_name", "target_state_id", "approve_differences"})):
        assert fields <= tools[name].inputSchema["properties"].keys()
        assert all(x in tools[name].description for x in fields)
    assert set(tools["page"].inputSchema["properties"]["action"]["enum"]) == {"list", "retrieve", "create", "update"}
    assert "project_id" in tools["page"].inputSchema["required"]
    enum = tools["workitem"].inputSchema["properties"]["action"]["enum"]
    assert "create" not in enum and "count" not in enum and "update" in enum
    rel = tools["workitem_relation"].inputSchema["properties"]["action"]["enum"]
    assert set(rel) == {"list", "create"}
    assert "task_upsert" in tools["workitem"].description


def call(mcp, name, args):
    async def go():
        async with Client(mcp) as c:
            return await c.call_tool(name, args, raise_on_error=False)

    res = run(go())
    text = "".join(getattr(b, "text", "") for b in res.content)
    return res.is_error, text


@pytest.mark.parametrize("name,args,code", [
    ("page", {"action": "list"}, "project_required"),
    ("page", {"action": "delete", "project_id": "p"}, "unsupported_on_ce"),
    ("page", {"action": "create", "project_id": "p", "parent_id": "p"}, "invalid_arguments"),
    ("list_customers", {}, "legacy_name"),  # старое имя скрытого инструмента
    ("workitem", {"action": "create", "project_id": "p", "name": "x"}, "unsupported_on_ce"),
    ("create_work_item", {"project_id": "p", "name": "x"}, "legacy_name"),  # старое имя
    # Codex 🔴: старое имя со старыми аргументами обходило запрет смены ключа и блокировку меток
    ("update_work_item", {"project_id": "p", "work_item_id": "i", "external_id": "z"}, "legacy_name"),
    ("manage_work_item_label", {"project_id": "p", "work_item_id": "i", "add_label_id": "l"}, "legacy_name"),
    ("create_intake_work_item", {"project_id": "p", "name": "x"}, "legacy_name"),
    # Codex 🔴: intake.create создаёт задачу без внешнего ключа
    ("intake", {"action": "create", "project_id": "p", "name": "x"}, "unsupported_on_ce"),
    ("intake", {"action": "update", "project_id": "p", "workitem_id": "i", "status": 1}, "unsupported_on_ce"),
    # Codex 🔴: пакет на десятки ID = десятки запросов за один вызов
    ("module", {"action": "manage_workitems", "project_id": "p", "module_id": "m",
                "remove_ids": [f"id{i}" for i in range(61)]}, "batch_too_large"),
    ("cycle", {"action": "manage_workitems", "project_id": "p", "cycle_id": "c",
               "add_ids": [f"id{i}" for i in range(11)]}, "batch_too_large"),
    ("workitem", {"project_id": "p"}, "action_required"),
    ("workitem", {"action": "update", "project_id": "p", "workitem_id": "i", "is_draft": False}, "forbidden_argument"),
    ("module", {"action": "manage_workitems", "project_id": "p", "module_id": "m",
                "add_ids": [f"a{i}" for i in range(10)], "remove_ids": [f"r{i}" for i in range(10)]}, "batch_too_large"),
    ("workitem_relation", {"action": "create", "project_id": "p", "workitem_id": "i", "relation_type": "relates_to",
                           "workitem_ids": ["j"], "bogus": 1}, "invalid_arguments"),
    ("workitem", {"action": "list", "project_id": "p", "external_source": "s", "external_id": "e", "bogus": 1},
     "invalid_arguments"),
    ("workitem", {"action": "update", "project_id": "p", "workitem_id": "i", "is_draft": True}, "forbidden_argument"),
    ("workitem", {"action": "manage_label", "project_id": "p", "workitem_id": "i", "add_label_id": "l",
                  "remove_label_id": "l"}, "invalid"),
    ("workitem_relation", {"action": "create", "project_id": "p", "workitem_id": "i", "relation_type": "relates_to",
                           "workitem_ids": ["j"], "relation_definition_label": "x"}, "unsupported_on_ce"),
    ("workitem", {"action": "count"}, "unsupported_on_ce"),
    ("workitem", {"action": "list"}, "project_required"),
    ("state", {"action": "list"}, "project_required"),
    ("workitem", {"action": "list", "project_id": "p", "pql": "priority = \"high\""}, "unsupported_on_ce"),
    ("workitem", {"action": "list", "project_id": "p", "external_id": "a"}, "incomplete_key"),
    ("workitem", {"action": "update", "project_id": "p", "workitem_id": "i", "external_id": "z"},
     "forbidden_argument"),
    ("workitem_relation", {"action": "delete", "project_id": "p", "workitem_id": "i", "related_workitem_id": "j"},
     "unsupported_on_ce"),
    ("project", {"action": "delete", "project_id": "p"}, "unsupported_on_ce"),
])
def test_gate_refuses(mcp, plane, name, args, code):
    is_error, text = call(mcp, name, args)
    assert plane.calls == [], "отказ должен случиться до первого HTTP-запроса"
    assert is_error
    payload = json.loads(text[text.index("{"):])
    assert payload["error"] == code
    assert payload["why"]


def test_external_key_lookup_through_gate(mcp, plane):
    pid = plane.add_project("SBX")
    item = plane.add_item(pid, "A", external_source="src", external_id="k1")
    is_error, text = call(mcp, "workitem", {"action": "list", "project_id": pid, "external_source": "src",
                                            "external_id": "k1"})
    assert not is_error
    data = json.loads(text)
    assert [r["id"] for r in data["results"]] == [item["id"]]
    is_error, text = call(mcp, "workitem", {"action": "list", "project_id": pid, "external_source": "src",
                                            "external_id": "nope"})
    assert json.loads(text)["results"] == []


def test_update_is_verified(mcp, plane):
    pid = plane.add_project("SBX")
    item = plane.add_item(pid, "A")
    is_error, text = call(mcp, "workitem", {"action": "update", "project_id": pid, "workitem_id": item["id"],
                                            "priority": "high"})
    assert not is_error, text
    data = json.loads(text)
    assert data["verified"] is True and data["mismatch"] == {}


def test_manage_label_is_verified(mcp, plane):
    pid = plane.add_project("SBX")
    item = plane.add_item(pid, "A")
    lid = plane.labels[pid][0]["id"]
    is_error, text = call(mcp, "workitem", {"action": "manage_label", "project_id": pid, "workitem_id": item["id"],
                                            "add_label_id": lid})
    assert not is_error, text
    assert json.loads(text)["verified"] is True
    assert plane.items[item["id"]]["labels"] == [lid]


def test_ambiguous_key_lookup_is_an_error_not_empty(mcp, plane):
    """Codex 🟡: 500 на точном поиске не должен выглядеть как «задачи нет»."""
    pid = plane.add_project("SBX")
    plane.add_item(pid, "A", external_source="src", external_id="dup")
    plane.add_item(pid, "B", external_source="src", external_id="dup", hidden=True)
    is_error, text = call(mcp, "workitem", {"action": "list", "project_id": pid, "external_source": "src",
                                            "external_id": "dup"})
    assert is_error and json.loads(text[text.index("{"):])["error"] == "ambiguous_lookup"


def test_every_sdk_request_is_counted(mcp, plane):
    """Codex 🔴: каждый HTTP-запрос SDK, а не один на вызов инструмента, проходит через ограничитель."""
    from plane_project_os import http

    pid = plane.add_project("SBX")
    item = plane.add_item(pid, "A")
    lid = plane.labels[pid][0]["id"]
    before_sent, before_calls = len(http.SENT), len(plane.calls)
    call(mcp, "workitem", {"action": "manage_label", "project_id": pid, "workitem_id": item["id"], "add_label_id": lid})
    made = len(plane.calls) - before_calls
    assert made >= 3  # SDK: GET + PATCH, шлюз: контрольный GET
    assert len(http.SENT) - before_sent == made


def test_cancel_keeps_lock_until_upstream_finishes(plane):
    """Codex 🟡: отмена вызова клиентом не должна отпускать блокировку задачи, пока upstream пишет."""
    import anyio
    from fastmcp.tools.tool import ToolResult

    from plane_project_os import state
    from plane_project_os.layer import CapabilityGate
    from plane_project_os.upsert import item_lock_name

    pid = plane.add_project("SBX")
    iid = plane.add_item(pid, "A")["id"]
    finished = []

    async def slow_upstream(_ctx):
        await anyio.sleep(0.3)
        finished.append(True)
        return ToolResult(content="{}")

    async def main():
        with anyio.move_on_after(0.05):
            await CapabilityGate()._guarded("workitem", "update", {"project_id": pid, "workitem_id": iid,
                                                                    "priority": "high"}, None, slow_upstream)
        assert finished == [True]  # отмена дождалась конца критической секции
        with state.locked(item_lock_name(iid), timeout=0.2):
            pass  # и блокировка свободна

    anyio.run(main)


def test_upstream_validation_error_becomes_tool_error(mcp, plane):
    pid = plane.add_project("SBX")
    iid = plane.add_item(pid, "A")["id"]
    is_error, text = call(mcp, "workitem", {"action": "update", "project_id": pid, "workitem_id": iid, "priorty": "high"})
    assert is_error and json.loads(text[text.index("{"):])["error"] == "invalid_arguments"
    assert not [c for c in plane.calls if c[0] == "PATCH"]


def test_writes_never_follow_redirects_and_foreign_hosts_bypass_limiter(plane, http_client, monkeypatch):
    import requests

    from plane_project_os import http

    pid = plane.add_project("SBX")
    http_client.request("POST", f"/projects/{pid}/work-items/", json={"name": "x"}, write=True)
    assert plane.kwargs_log[-1]["method"] == "POST" and plane.kwargs_log[-1]["allow_redirects"] is False
    before = len(http.SENT)
    monkeypatch.setattr(http, "_raw_request", lambda *a, **k: type("R", (), {"status_code": 429, "headers": {}})())
    requests.Session().request("GET", "http://elsewhere.test/x")
    assert len(http.SENT) == before and http.RATE._paused_until == 0.0  # чужой 429 не тормозит Plane
