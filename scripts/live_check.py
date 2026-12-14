"""Живая проверка слоя на настоящем Plane. Пишет ТОЛЬКО в песочницу MCPTEST.

Защиты: песочница ищется по identifier и сверяется с известным UUID; любой другой проект —
отказ до первой записи. Удаляются только задачи, созданные этим прогоном (по id).
Лимит Plane (60/мин на токен) общий с живыми агентами — скрипт идёт через ограничитель.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid

SANDBOX_IDENT = "MCPTEST"
SANDBOX_ID = os.environ.get("PROJECT_OS_TEST_PROJECT_ID")
WORKSPACE_ID = os.environ.get("PROJECT_OS_WORKSPACE_ID")
RUN = uuid.uuid4().hex  # полный UUID: совпадение с чужими ключами исключено
SRC = "live-check"

os.environ["PLANE_MCP_STATE_DIR"] = tempfile.mkdtemp(prefix="project-os-live-")
os.environ["PLANE_MCP_HISTORY_DIR"] = os.path.join(os.environ["PLANE_MCP_STATE_DIR"], "history")
# Лимит Plane 60/мин на токен общий с боевым MCP и живыми агентами — тесту достаётся малая часть.
os.environ["PLANE_MCP_RATE_PER_MIN"] = "15"

from fastmcp import Client  # noqa: E402
from plane_mcp.server import get_stdio_mcp  # noqa: E402

from plane_project_os.http import PlaneHTTP  # noqa: E402
from plane_project_os.layer import apply  # noqa: E402
from plane_project_os.documents import DOC  # noqa: E402

results: list[tuple[str, bool, str]] = []
created: dict[str, str] = {}  # id → external_id: удаляем только то, что СОЗДАЛ этот прогон


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(("PASS " if ok else "FAIL ") + name + (f" — {detail}" if detail and not ok else ""), flush=True)


def sandbox(http: PlaneHTTP) -> str:
    if not SANDBOX_ID or not WORKSPACE_ID:
        sys.exit("Set PROJECT_OS_TEST_PROJECT_ID and PROJECT_OS_WORKSPACE_ID before running live tests")
    body = http.ok(http.get("/projects/", per_page=100), "GET", "/projects/")
    rows = body.get("results", body)
    hits = [p for p in rows if p["identifier"] == SANDBOX_IDENT]
    if len(hits) != 1 or hits[0]["id"] != SANDBOX_ID or str(hits[0].get("workspace")) != WORKSPACE_ID:
        sys.exit("песочница MCPTEST не найдена или её id не совпал — ничего не пишу")
    return SANDBOX_ID


async def call(c: Client, name: str, args: dict):
    res = await c.call_tool(name, args, raise_on_error=False)
    text = "".join(getattr(b, "text", "") for b in res.content)
    try:
        data = json.loads(text[text.index("{"):]) if "{" in text else text
    except ValueError:
        data = text
    return res.is_error, data


RACE_CHILD = r"""
import os, sys, time, json
from plane_project_os.http import PlaneHTTP
from plane_project_os.keys import ExtKey
from plane_project_os.upsert import Upserter, build_fields
pid, src, eid, start = sys.argv[1:5]
while time.time() < float(start):
    time.sleep(0.005)
r = Upserter(PlaneHTTP.from_context()).run(ExtKey.of(pid, src, eid), build_fields(name="race " + eid))
print(json.dumps({"status": r["status"], "id": (r.get("item") or {}).get("id")}))
"""


def race(pid: str, eid: str) -> list[dict]:
    start = str(time.time() + 1.5)
    env = {**os.environ, "PLANE_MCP_RATE_PER_MIN": "5"}  # общий state dir => общий flock
    procs = [subprocess.Popen([sys.executable, "-c", RACE_CHILD, pid, SRC, eid, start], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
    results = []
    for proc in procs:
        try:
            stdout, stderr = proc.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout, stderr = proc.communicate()
        if proc.returncode or not stdout.strip():
            # Report the exception type only. A sibling might still own a fixture.
            kind = stderr.strip().splitlines()[-1].split(":")[0] if stderr.strip() else "no output"
            results.append({"status": "child_failed", "id": None, "exit": proc.returncode,
                            "kind": kind if kind.replace(".", "").isidentifier() else "unknown"})
        else:
            results.append(json.loads(stdout.strip().splitlines()[-1]))
    return results


async def check_documents(c, pid, task_id):
    if pid != SANDBOX_ID or task_id not in created:
        raise RuntimeError("проверка документов только на своих карточках MCPTEST")
    key = "source/" + RUN
    marker = "Фраза " + RUN[:12]
    args = dict(project_id=pid, key=key, text="### " + marker + "\n\n1. `Alpha`\n2. Beta", title="Пример " + RUN)
    _, doc = await call(c, "document_save", args)
    if doc.get("status") == "created" and doc.get("id"):
        created[doc["id"]] = key
    check("создание документа в MCPTEST", doc.get("status") == "created" and doc.get("verified"), str(doc)[:300])
    if doc.get("id") not in created:
        return
    iid = doc["id"]
    _, got = await call(c, "document_read", dict(project_id=pid, key=key))
    check("чтение расшифровки", got.get("text") == args["text"], str(got)[:300])
    _, resp = await call(c, "task_search", dict(projects=[pid], text=marker, view="sources"))
    check("поиск внутри текста", [i["id"] for i in resp.get("results", [])] == [iid], str(resp)[:300])
    _, cite = await call(c, "task_cite", dict(project_id=pid, workitem_id=task_id, source_ids=[iid],
                                             change={"reason": "live test", "group_id": RUN}))
    check("ссылка задачи на источник", cite.get("verified") is True, str(cite)[:300])
    _, timeline = await call(c, "item_history", dict(project_id=pid, workitem_id=task_id))
    check("версия задачи с основанием", timeline.get("latest", 0) >= 3 and
          timeline["versions"][0]["change"].get("source_ids") == [iid], str(timeline)[:160])
    if timeline.get("latest", 0) >= 3:
        _, restored = await call(c, "item_restore", dict(project_id=pid, workitem_id=task_id, revision=1,
                                 expected_revision=timeline["latest"], fields=["priority"],
                                 change={"reason": "live test undo"}))
        check("возврат одного поля отдельной версией", restored.get("verified") and
              restored.get("revision") == timeline["latest"] + 1, str(restored)[:160])
    _, scan = await call(c, "project_review", dict(project_id=pid, action="scan"))
    check("обзор проекта с историей", scan.get("status") == "reviewing" and scan.get("scanned", 0) >= 3,
          str(scan)[:180])
    if scan.get("run_id"):
        _, receipt = await call(c, "project_review", dict(project_id=pid, action="complete",
                                run_id=scan["run_id"], summary="Проверен возврат поля"))
        _, reports = await call(c, "project_review", dict(project_id=pid, action="runs"))
        check("отчёт прохода сохранён", receipt.get("status") == "complete" and
              reports["runs"][0]["status"] == "complete")
    from plane_project_os import pages
    from html import escape
    _, dest = await call(c, "page", dict(project_id=pid, action="create", external_id=key,
                       name="MCPTEST import & " + RUN, change={"reason": "test migration"},
                       description_html="<h3>" + escape(marker) + "</h3><ol><li><p><code>Alpha</code></p></li><li><p>Beta</p></li></ol>"))
    check("migration target created", dest.get("status") == "created", dest.get("status"))
    if dest.get("status") == "created":
        try:
            pair = dict(project_id=pid, workitem_id=iid, page_id=dest["id"])
            _, rejected = await call(c, "document_migrate", dict(pair, target_state_name="missing-" + RUN))
            states = rejected.get("available_states") or []
            check("migration state diagnostics", rejected.get("code") == "target_not_found"
                  and rejected.get("written") is False and bool(states))
            if not states:
                return
            target = states[0]
            _, preview = await call(c, "document_migrate", dict(pair, target_state_name=target["name"]))
            check("migration preview", preview.get("status") == "preview" and preview.get("text_match") == "markdown",
                  preview.get("status"))
            if not preview.get("plan"):
                return
            _, current = await call(c, "page", dict(action="retrieve", project_id=pid, page_id=dest["id"]))
            _, revised = await call(c, "page_edit", dict(project_id=pid, page_id=dest["id"],
                         expected_version=current["version"], change={"reason": "MCPTEST newer Page"},
                         description_html="<h3>" + escape(marker) + "</h3><p>New decision</p>"))
            check("migration newer Page", revised.get("verified") is True)
            apply = dict(pair, action="apply", target_state_id=target["id"], change={"reason": "MCPTEST review"})
            _, stale = await call(c, "document_migrate", dict(apply, plan=preview["plan"], approve_differences=True))
            check("migration stale approval blocked", stale.get("code") == "stale_plan" and stale.get("written") is False)
            _, review = await call(c, "document_migrate", dict(pair, target_state_name=target["name"]))
            check("migration review plan", review.get("status") == "needs_review" and review.get("can_approve")
                  and review.get("differences", {}).get("text") and review.get("plan"))
            if review.get("plan"):
                apply["plan"] = review["plan"]
                _, denied = await call(c, "document_migrate", apply)
                check("migration review required", denied.get("status") == "needs_review" and denied.get("written") is False)
                _, migrated = await call(c, "document_migrate", dict(apply, approve_differences=True))
                check("verified old document migration", migrated.get("verified") and
                      migrated.get("approved_differences") == ["text"] and
                      migrated.get("target_state") == target == preview.get("target_state"), migrated.get("status"))
                _, same = await call(c, "document_migrate", dict(apply, approve_differences=True))
                check("migration review replay", same.get("status") == "unchanged" and same.get("written") is False)
        finally:
            clean = pages.exchange({"token": PlaneHTTP.from_context().headers["X-Api-Key"], "workspace": PlaneHTTP.from_context().workspace,
                                    "args": dict(action="cleanup_test", project_id=pid, external_id=RUN,
                                                 fixture="import", page_id=dest["id"])})
            check("migration fixture cleanup", clean.get("status") == "clean")
    upload = dict(project_id=pid, workitem_id=iid, filename="sample.txt", text=marker)
    _, attached = await call(c, "document_attach", upload)
    check("файл загружен и виден в Plane", attached.get("status") == "uploaded" and attached.get("verified"), str(attached)[:300])
    if attached.get("verified"):
        _, again = await call(c, "document_attach", upload)
        check("повтор без дубля вложения", again.get("status") == "unchanged" and
              again.get("attachment_id") == attached["attachment_id"], str(again)[:300])
        error, data = await call(c, "workitem_attachment", dict(project_id=pid, workitem_id=iid,
                                 action="read", attachment_id=attached["attachment_id"]))
        check("файл скачан и содержимое совпало", not error and marker in str(data))


async def check_pages(c, pid):
    from plane_project_os import pages
    if pid != SANDBOX_ID:
        raise RuntimeError("MCPTEST only")
    # Each update sends the previous editor state alongside the new HTML.
    # Exercise large inputs even when the requested edit is much smaller.
    initial = "<h2>Проверка Pages</h2><p>Текст &amp; данные " + RUN + "</p>"
    initial += "<p>" + "x" * (88 * 1024 - len(initial.encode()) - 7) + "</p>"
    args = dict(action="create", project_id=pid, external_source=SRC, external_id=RUN,
                name="MCPTEST R&D " + RUN, description_html=initial)
    attempts = await asyncio.gather(*(call(c, "page", args) for _ in range(3)))
    doc = next((out for err, out in attempts if not err and out.get("status") == "created"), {})
    made = doc.get("verified")
    check("параллельное создание без повторной записи",
          sum(not err and out.get("status") == "created" for err, out in attempts) == 1
          and all(not err and (out.get("status") in ("created", "unchanged") and out.get("id") == doc.get("id")
                  or out.get("status") == "busy" and out.get("written") is False) for err, out in attempts),
          str([out.get("status") if isinstance(out, dict) else str(out)[:60] for _, out in attempts]))
    check("88 KiB native page created and verified", made and len(initial.encode()) == 88 * 1024, str(doc)[:240])
    if not made:
        raise RuntimeError("native page check failed")
    try:
        _, read = await call(c, "page", dict(action="retrieve", project_id=pid, page_id=doc["id"]))
        check("заголовок, HTML, Yjs и адрес /pages/", read.get("name") == args["name"]
              and "Текст & данные " + RUN in read.get("text", "") and read.get("editor_binary")
              and "/pages/" + doc["id"] in read.get("url", ""), str(read)[:220])
        import hashlib
        check("хеш HTML доступен при чтении и записи", doc.get("content_sha256") ==
              hashlib.sha256(read["description_html"].encode()).hexdigest() == read.get("content_sha256"))
        _, repeat = await call(c, "page", args)
        check("повтор без дубля", repeat.get("status") == "unchanged" and repeat.get("id") == doc["id"], str(repeat))
        args2 = dict(project_id=pid, page_id=doc["id"])
        meta = dict(reason="MCPTEST: изменение по основанию", group_id=RUN, locator="test §1")
        latest = read
        for revision, size in enumerate((34, 68, 110), start=2):
            prefix = f"Версия {revision} " + "данные для проверки & итог " * (size * 18)
            escaped = prefix.replace("&", "&amp;")
            padding = "x" * (size * 1024 - len(("<p>" + escaped + "</p>").encode()))
            body = prefix + padding
            edit = dict(**args2, expected_version=latest["version"], change=meta,
                        description_html=f"<p>{escaped}{padding}</p>")
            _, changed = await call(c, "page_edit", edit)
            check(f"{size} KiB edit keeps page UUID", changed.get("verified") and changed["id"] == doc["id"]
                  and changed.get("revision") == revision, str(changed)[:230])
            if revision == 2:
                _, conflict = await call(c, "page", dict(edit, action="update"))
                check("устаревшая версия отклонена", conflict.get("status") == "conflict", str(conflict)[:160])
            _, latest = await call(c, "page", dict(action="retrieve", **args2))
            check(f"{size} KiB HTML edit and text digest", len(edit["description_html"].encode()) == size * 1024
                  and latest.get("text") == body and latest.get("editor_binary")
                  and latest.get("text_sha256") == hashlib.sha256(body.encode()).hexdigest())
        upload = dict(**args2, action="upload", filename="протокол.txt", text="Файл " + RUN,
                      change=meta, expected_version=latest["version"])
        _, sent = await call(c, "page_attachment", upload)
        check("вложение в нативную страницу", sent.get("verified") and sent.get("revision") == 5,
              str(sent)[:220])
        if sent.get("verified"):
            aid = sent["attachment"]["attachment_id"]
            _, again = await call(c, "page_attachment", upload)
            check("повтор файла без дубля", again.get("status") == "unchanged"
                  and again["attachment"]["attachment_id"] == aid)
            _, got = await call(c, "page_attachment", dict(**args2, action="read", attachment_id=aid))
            import base64
            check("байты вложения совпадают", got.get("verified") and
                  base64.b64decode(got["data_base64"]) == upload["text"].encode())
            _, stored = await call(c, "page", dict(**args2, action="retrieve"))
            check("видимая ссылка и исходный текст", sent["attachment"]["url"] in stored["links"]
                  and "Версия 4" in stored["text"] and "протокол.txt" in stored["text"])
            _, log = await call(c, "page_history", dict(**args2, revision=2))
            check("история и основание правки", all(log.get("change", {}).get(k) == v for k, v in meta.items())
                  and log["change"].get("connection") == sent.get("connection") and sent.get("connection") and "Версия 2" in log["description_html"])
            _, back = await call(c, "page_restore", dict(**args2, revision=1, change=meta,
                                                        expected_version=stored["version"]))
            _, final = await call(c, "page", dict(**args2, action="retrieve"))
            check("возврат создаёт шестую версию", back.get("revision") == 6 and
                  final["text"] == read["text"] and len(final["attachments"]) == 1, str(back)[:150])
            check("restore retains heading levels", "<h2" in final["description_html"])
        _, by_key = await call(c, "page", dict(action="retrieve", project_id=pid, key=RUN,
                                               external_source=SRC, format="text", limit=12))
        check("page key and compact text", by_key.get("id") == doc["id"] and "description_html" not in by_key
              and by_key.get("next_offset") == 12)
        _, found = await call(c, "page_search", dict(project_id=pid, text="Текст & данные " + RUN))
        check("page search via bridge", [r["id"] for r in found.get("results", [])] == [doc["id"]])
        add = dict(**args2, change=meta, heading="Проверка Pages")
        first = dict(**add, operation_id=RUN+"1", description_html="<p>Alpha-" + RUN + "</p>")
        second = dict(**add, operation_id=RUN+"2", description_html="<p>Beta-" + RUN + "</p>")
        replies = await asyncio.gather(call(c, "page_append", first), call(c, "page_append", second))
        check("concurrent section append", all(v.get("verified") for _, v in replies),
              str([v.get("status") for _, v in replies]))
        _, repeat = await call(c, "page_append", first)
        _, wrong = await call(c, "page_append", dict(first, description_html="<p>Different</p>"))
        _, latest = await call(c, "page", dict(**args2, action="retrieve", format="text"))
        check("append once, collision rejected", repeat.get("replay") and wrong.get("status") == "conflict"
              and all(latest["text"].count(x + RUN) == 1 for x in ("Alpha-", "Beta-")))
        _, scan = await call(c, "project_review", dict(project_id=pid, action="scan"))
        check("project_review видит Pages", any(x["id"] == doc["id"] for x in scan.get("pages", [])))
        if scan.get("run_id"):
            await call(c, "project_review", dict(project_id=pid, action="complete",
                       run_id=scan["run_id"], summary="MCPTEST Pages"))
        _, listing = await call(c, "page", dict(action="list", project_id=pid))
        check("страница в списке ровно одна", [r["id"] for r in listing.get("results", [])
              if r["external_id"] == RUN] == [doc["id"]], str(listing)[:200])
    finally:
        result = pages.exchange({"token": PlaneHTTP.from_context().headers["X-Api-Key"],
                                 "workspace": PlaneHTTP.from_context().workspace, "args":
                                 dict(action="cleanup_test", project_id=pid, external_id=RUN, page_id=doc["id"])})
        check("очистка только своей страницы MCPTEST", result.get("status") == "clean", str(result))
        _, after = await call(c, "page", dict(action="list", project_id=pid))
        check("песочница чиста от страниц прогона", after.get("status") == "ok"
              and not after.get("next_cursor") and not any(r["id"] == doc["id"] for r in after["results"]))


async def check_import(c, pid):
    import base64
    import hashlib
    from plane_project_os import pages

    if pid != SANDBOX_ID:
        raise RuntimeError("MCPTEST only")
    data = b"R&D\r\nA    B\n" + RUN.encode()
    digest = hashlib.sha256(data).hexdigest()
    args = dict(project_id=pid, filename="fixture.txt", data_base64=base64.b64encode(data).decode(),
                sha256=digest, key=RUN, title="MCPTEST import & " + RUN, change={"reason": "Sandbox fixture"})
    try:
        err, imported = await call(c, "page_import", args)
        check("импорт из байтов с проверкой оригинала", not err and imported.get("verified")
              and imported.get("file_sha256") == digest, str(imported)[:280])
        if not err and imported.get("verified"):
            _, repeat = await call(c, "page_import", args)
            check("повтор импорта", repeat.get("status") == "unchanged" and repeat["id"] == imported["id"])
            _, read = await call(c, "page", dict(action="retrieve", project_id=pid, page_id=imported["id"]))
            _, listed = await call(c, "page", dict(action="list", project_id=pid, per_page=50))
            row = next((r for r in listed.get("results", []) if r["id"] == imported["id"]), {})
            normalized = data.replace(b"\r\n", b"\n")
            check("list, retrieve and original text share the same digest",
                  row.get("text_sha256") == read.get("text_sha256") == imported.get("text_sha256")
                  == hashlib.sha256(normalized).hexdigest() and read.get("text") == normalized.decode()
                  and "text" not in row and "description_html" not in row)
            _, tree = await call(c, "page_index", dict(project_id=pid))
            check("навигация связывает источник", imported["url"] in tree.get("description_html", ""))
    finally:
        http = PlaneHTTP.from_context()
        for row in pages.inventory(http, pid):
            if row["external_id"] == "source/" + RUN and row["name"] == args["title"]:
                result = pages.exchange({"token": http.headers["X-Api-Key"], "workspace": http.workspace,
                                         "args": dict(action="cleanup_test", project_id=pid, fixture="import",
                                                      external_id=RUN, page_id=row["id"])})
                check("удалён тестовый импорт", result.get("status") == "clean")
        check("песочница чиста от импорта", all(row["external_id"] != "source/" + RUN
                                               for row in pages.inventory(http, pid)))


async def check_queue(c, pid):
    from plane_project_os import pages
    if pid != SANDBOX_ID:
        raise RuntimeError("MCPTEST only")
    html = ('<table><tbody><tr><th><p>Ждёт владельца</p></th></tr>'
            '<tr><td><p>Topic row</p></td></tr></tbody></table>'
            '<h2>Ждёт владельца</h2><ul><li><p>Alpha</p></li><li><p>Beta</p></li></ul>'
            '<h2>Other</h2><p><a href="https://example.org/one">One</a> '
            '<a href="https://example.org/two">Two</a></p>')
    _, page = await call(c, "page", dict(action="create", project_id=pid, external_id="queue",
                         description_html=html, name="MCPTEST queue " + RUN, change={"reason": "queue fixture"}))
    check("queue fixture created", page.get("status") == "created", page.get("status"))
    if page.get("status") != "created":
        return
    try:
        _, summary = await call(c, "project_brief", dict(project_id=pid))
        excerpt = summary.get("pages", {}).get("queue", {}).get("excerpt", "")
        check("owner list excludes topics", excerpt.splitlines() == ["Alpha", "Beta"])
        args = dict(action="retrieve", project_id=pid, page_id=page["id"], format="text", limit=5)
        _, short = await call(c, "page", args)
        _, linked = await call(c, "page", dict(args, include_links=True))
        check("compact slice omits URLs", short.get("link_count") == 2 and "links" not in short
              and len(linked.get("links", [])) == 2 and short.get("text") == linked.get("text"))
    finally:
        http = PlaneHTTP.from_context()
        clean = pages.exchange({"token": http.headers["X-Api-Key"], "workspace": http.workspace,
                                "args": dict(action="cleanup_test", project_id=pid, external_id=RUN,
                                             fixture="queue", page_id=page["id"])})
        check("queue fixture cleanup", clean.get("status") == "clean")


async def main() -> None:
    http = PlaneHTTP.from_context()
    pid = sandbox(http)
    mcp = apply(get_stdio_mcp())
    async with Client(mcp) as c:
        catalog = {t.name: t for t in await c.list_tools()}
        names = set(catalog)
        for tool, fields in (("page", {"key", "format", "limit", "include_links"}),
                             ("document_migrate", {"target_state_name", "target_state_id", "approve_differences"})):
            check("fresh schema " + tool, fields <= catalog[tool].inputSchema["properties"].keys()
                  and all(x in catalog[tool].description for x in fields))
        check("каталог: 38 инструмент, свои на месте", len(names) == 38 and {"page", "page_import", "page_index", "page_search", "page_append", "project_brief", "project_current", "task_batch", "document_migrate", "write_check", "page_attachment", "page_edit", "page_history", "page_restore", "project_guide", "task_upsert", "task_search", "document_save", "document_read", "document_attach", "task_cite", "item_history", "item_restore", "project_review"} <= names,
              str(sorted(names)))
        await check_pages(c, pid)
        await check_import(c, pid)
        await check_queue(c, pid)

        k1 = f"{RUN}-1"
        _, r = await call(c, "task_upsert", {"project_id": pid, "external_source": SRC, "external_id": k1,
                                             "name": f"live {RUN} one", "priority": "high"})
        ok = isinstance(r, dict) and r.get("status") == "created" and r.get("verified")
        if not ok:
            sys.exit(f"первое создание не прошло ({r}) — дальше не иду, чтобы не трогать чужое")
        created[r["item"]["id"]] = k1
        check("upsert: создание с проверкой", ok, str(r))
        _, r2 = await call(c, "task_upsert", {"project_id": pid, "external_source": SRC, "external_id": k1,
                                              "name": f"live {RUN} one", "priority": "high"})
        check("upsert: повтор → unchanged", r2.get("status") == "unchanged", str(r2))
        _, r3 = await call(c, "task_upsert", {"project_id": pid, "external_source": SRC, "external_id": k1,
                                              "priority": "low"})
        check("upsert: частичное обновление", r3.get("status") == "updated" and r3.get("verified")
              and r3["item"]["name"] == f"live {RUN} one", str(r3))
        item1 = r["item"]["id"] if ok else None

        _, lk = await call(c, "workitem", {"action": "list", "project_id": pid, "external_source": SRC,
                                           "external_id": k1})
        check("workitem list по ключу → ровно эта задача",
              [x["id"] for x in lk.get("results", [])] == [item1], str(lk)[:300])
        err, up = await call(c, "workitem", {"action": "update", "project_id": pid, "workitem_id": item1,
                                             "priority": "urgent"})
        check("workitem update сверен", not err and up.get("verified") is True, str(up)[:300])
        err, bad = await call(c, "workitem", {"action": "create", "project_id": pid, "name": "x"})
        check("workitem create закрыт", err and bad.get("error") == "unsupported_on_ce", str(bad))
        err, bad = await call(c, "update_work_item", {"project_id": pid, "work_item_id": item1, "external_id": "z"})
        check("старое имя update_work_item закрыто", err and bad.get("error") == "legacy_name", str(bad))
        err, bad = await call(c, "intake", {"action": "create", "project_id": pid, "name": "x"})
        check("intake create закрыт", err and bad.get("error") == "unsupported_on_ce", str(bad))
        err, bad = await call(c, "workitem", {"project_id": pid})
        check("вызов без action — наша ошибка", err and bad.get("error") == "action_required", str(bad))

        _, r = await call(c, "task_upsert", {"project_id": pid, "external_source": SRC, "external_id": f"{RUN}-2",
                                             "name": f"live {RUN} two"})
        if r.get("status") != "created" or not r.get("verified"):
            check("вторая задача создана этим прогоном", False, str(r))
            return
        item2 = r["item"]["id"]
        created[item2] = f"{RUN}-2"
        _, rel = await call(c, "workitem_relation", {"action": "create", "project_id": pid, "workitem_id": item1,
                                                     "relation_type": "relates_to", "workitem_ids": [item2]})
        check("связь создана и видна с обеих сторон", rel.get("status") == "ok" and rel.get("applied") == [item2],
              str(rel))
        _, rel2 = await call(c, "workitem_relation", {"action": "create", "project_id": pid, "workitem_id": item1,
                                                      "relation_type": "duplicate", "workitem_ids": [item2]})
        check("молча отброшенная связь распознана", rel2.get("status") == "not_applied", str(rel2))
        _, rl = await call(c, "workitem_relation", {"action": "list", "project_id": pid, "workitem_id": item2})
        check("связи читаются", [x["issue_id"] for x in rl["relations"]["relates_to"]] == [item1], str(rl)[:300])

        _, s = await call(c, "task_search", {"projects": [SANDBOX_IDENT], "text": RUN, "limit": 1})
        page1 = [x["id"] for x in s.get("results", [])]
        _, s2 = await call(c, "task_search", {"projects": [SANDBOX_IDENT], "text": RUN, "limit": 1,
                                              "cursor": s.get("next_cursor") or ""})
        both = page1 + [x["id"] for x in s2.get("results", [])]
        check("поиск: 2 страницы по 1 = обе задачи", set(both) == {item1, item2} and len(both) == 2, f"{s} | {s2}")
        _, sw = await call(c, "task_search", {"projects": [pid], "text": RUN, "limit": 5})
        check("поиск в песочнице", {x["id"] for x in sw.get("results", [])} == {item1, item2},
              str(sw)[:300])

        _, warning = await call(c, "write_check", dict(text="tester@example.org"))
        check("privacy preflight", warning.get("warnings") == ["email"] and not warning["written"])
        rows = [dict(external_source=SRC, external_id=k1, description="Test " + RUN)]
        request = dict(project_id=pid, records=rows, change={"reason": "live description"})
        _, plan = await call(c, "task_batch", request)
        _, batch = await call(c, "task_batch", dict(request, action="apply", plan=plan["plan"]))
        check("batch with verified task text", batch.get("verified") and batch["results"][0]["text_sha256"]
              == __import__("hashlib").sha256(("Test " + RUN).encode()).hexdigest())
        _, brief = await call(c, "project_brief", dict(project_id=pid))
        check("brief and stamp", "skill_version" in brief and len(brief.get("current", [])) >= 2)
        _, current = await call(c, "project_current", dict(project_id=pid))
        check("current preview", current.get("count", 0) >= 2 and RUN in current["description_html"])
        await check_documents(c, pid, item1)

    for n in range(2):
        eid = f"{RUN}-race{n}"
        outs = race(pid, eid)
        for o in outs:
            if o.get("status") in ("created", "unchanged") and o.get("id"):
                created[o["id"]] = eid
        statuses = sorted(o["status"] for o in outs)
        ids = {o["id"] for o in outs}
        check(f"гонка двух процессов #{n}: одна задача", statuses == ["created", "unchanged"] and len(ids) == 1,
              str(outs))


def entrypoint_check() -> None:
    """Настоящая точка входа службы: stdio, каталог состояния, чистый stdout (только JSON-RPC)."""
    from fastmcp.client.transports import StdioTransport

    async def go():
        env = {k: v for k, v in os.environ.items()}
        transport = StdioTransport(command=os.path.join(os.path.dirname(sys.executable), "plane-project-os"),
                                   args=["stdio"], env=env, cwd=os.getcwd())
        async with Client(transport) as c:
            return {t.name for t in await c.list_tools()}

    names = asyncio.run(go())
    check("точка входа stdio: 38 инструмент", len(names) == 38 and "page" in names, str(sorted(names)))


def cleanup() -> None:
    http = PlaneHTTP.from_context()
    for iid, eid in sorted(created.items()):
        path = f"/projects/{SANDBOX_ID}/work-items/{iid}/"
        item = http.get(path).body or {}
        src = DOC if eid == "source/" + RUN else SRC
        if item.get("external_source") != src or item.get("external_id") != eid:
            check(f"ключ при очистке {iid}", False)
            print(f"cleanup {iid}: ключ не совпал ({item.get('external_source')}, {item.get('external_id')}) — не удаляю")
            continue
        resp = http.request("DELETE", path, write=True)
        print(f"cleanup {iid}: {resp.status}", flush=True)
        if resp.status != 204:
            check(f"удаление {iid}", False, f"HTTP {resp.status}")
    from plane_project_os.search import Search, _cache

    _cache.clear()
    page = Search(http).run(projects=[SANDBOX_IDENT], text=RUN, limit=100)
    left = page["results"]
    while page.get("next_cursor") and not left:
        page = Search(http).run(projects=[SANDBOX_IDENT], text=RUN, limit=100, cursor=page["next_cursor"])
        left.extend(page["results"])
    check("песочница чиста от задач этого прогона", not left, str([x["id"] for x in left]))


if __name__ == "__main__":
    sandbox(PlaneHTTP.from_context())
    try:
        asyncio.run(main())
        entrypoint_check()
    finally:
        cleanup()
    bad = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(bad)}/{len(results)} PASS")
    sys.exit(1 if bad else 0)
