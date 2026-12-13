"""Связи задач на Plane CE через маршрут `…/work-items/{id}/relations/` (GET, POST).

Факты разведки 12.12 (песочница MCPTEST):
- типы: blocking, blocked_by, duplicate, relates_to, start_after, start_before, finish_after, finish_before;
- blocking / start_after / finish_after хранятся обратной записью (у цели — blocked_by / start_before / ...);
- одна связь на УПОРЯДОЧЕННУЮ пару после разворота: вторая связь другого типа на ту же упорядоченную
  пару молча отбрасывается (201 и пустой массив), на обратную пару — создаётся;
- повтор той же связи безопасен; удаления нет (DELETE → 405).
Поэтому после записи проверяем каждую цель с ОБЕИХ сторон.
"""

from __future__ import annotations

import time
from typing import Any

from plane_project_os import state
from plane_project_os.http import OutcomeUnknown, PlaneHTTP, PlaneHTTPError, RateLimited

TYPES = ("blocking", "blocked_by", "duplicate", "relates_to", "start_after", "start_before",
         "finish_after", "finish_before")
INVERSE = {
    "blocking": "blocked_by", "blocked_by": "blocking",
    "start_after": "start_before", "start_before": "start_after",
    "finish_after": "finish_before", "finish_before": "finish_after",
    "duplicate": "duplicate", "relates_to": "relates_to",
}
MAX_TARGETS = 10
LOST_RESPONSE_WAIT = 3.0


def _path(project_id: str, item_id: str) -> str:
    return f"/projects/{project_id}/work-items/{item_id}/relations/"


def list_relations(http: PlaneHTTP, project_id: str, item_id: str) -> dict[str, list[dict]]:
    path = _path(project_id, item_id)
    body = http.ok(http.get(path), "GET", path)
    return {t: body.get(t, []) for t in TYPES}


def _ids(rel: dict[str, list[dict]], rtype: str) -> set[str]:
    return {str(x.get("issue_id")) for x in rel.get(rtype, [])}


def _exists(http: PlaneHTTP, project_id: str, item_id: str) -> dict | None:
    path = f"/projects/{project_id}/work-items/{item_id}/"
    resp = http.get(path, fields="id,project,name,sequence_id")
    if resp.status == 404:
        return None
    return http.ok(resp, "GET", path)


def create_relation(http: PlaneHTTP, project_id: str, item_id: str, relation_type: str, targets: list[str],
                    target_project_id: str = "") -> dict[str, Any]:
    if relation_type not in TYPES:
        return {"status": "invalid", "reason": f"relation_type должен быть одним из: {', '.join(TYPES)}"}
    targets = [t for t in dict.fromkeys(targets or []) if t]
    if not targets:
        return {"status": "invalid", "reason": "нужен хотя бы один workitem_ids"}
    if len(targets) > MAX_TARGETS:
        return {"status": "invalid", "reason": f"не больше {MAX_TARGETS} целей за вызов"}
    if item_id in targets:
        return {"status": "invalid", "reason": "задача не может ссылаться сама на себя"}
    tproject = target_project_id or project_id

    # Проверка обеих сторон до записи: связи бывают межпроектными, а Plane проверяет только
    # принадлежность исходной задачи проекту из URL.
    if not _exists(http, project_id, item_id):
        return {"status": "invalid", "reason": f"исходная задача {item_id} не найдена в проекте {project_id}"}
    missing = [t for t in targets if not _exists(http, tproject, t)]
    if missing:
        return {"status": "invalid", "reason": f"цели не найдены в проекте {tproject}", "missing": missing,
                "next": "межпроектные связи через MCP пока не поддержаны — создайте их в веб-интерфейсе"}

    path = _path(project_id, item_id)
    lost = ""
    with state.locked(f"item:{item_id}"):
        before = list_relations(http, project_id, item_id)  # снимок «до» — под той же блокировкой
        try:
            resp = http.request("POST", path, json={"relation_type": relation_type, "issues": targets}, write=True)
        except RateLimited as exc:
            return {"status": "rate_limited", "retry_after": exc.retry_after, "written": False}
        except OutcomeUnknown as exc:
            lost = str(exc)
            time.sleep(LOST_RESPONSE_WAIT)  # запоздавший POST успевает завершиться до сверки
        else:
            if resp.status != 201:
                raise PlaneHTTPError(resp.status, resp.body, "POST", path)
        try:
            after = list_relations(http, project_id, item_id)
        except (RateLimited, PlaneHTTPError, OutcomeUnknown, OSError) as exc:
            return {"status": "outcome_unknown" if lost else "written_unverified", "written": None if lost else True,
                    "reason": f"контрольное чтение связей не удалось: {exc}", "targets": targets}

    applied, already, not_applied, unknown = [], [], [], []
    for t in targets:
        fwd_ok = t in _ids(after, relation_type)
        try:
            back_ok = item_id in _ids(list_relations(http, tproject, t), INVERSE[relation_type])
        except (RateLimited, PlaneHTTPError, OutcomeUnknown, OSError) as exc:
            unknown.append({"workitem_id": t, "seen_from_source": fwd_ok, "reason": f"проверка цели не удалась: {exc}"})
            continue
        if fwd_ok and back_ok:
            (already if t in _ids(before, relation_type) else applied).append(t)
        elif lost and not (fwd_ok or back_ok):
            unknown.append({"workitem_id": t, "reason": "ответ на запись потерян, связь пока не видна"})
        else:
            other = [rt for rt in TYPES if rt != relation_type and t in _ids(after, rt)]
            not_applied.append({
                "workitem_id": t,
                "reason": ("у пары уже есть связь " + ", ".join(other) + ": Plane хранит одну связь на "
                           "упорядоченную пару и молча отбросил новую") if other else
                          "связь не появилась ни с одной стороны" if not (fwd_ok or back_ok) else
                          "связь видна только с одной стороны",
                "instead": "удалите старую связь в веб-интерфейсе (задача → Relations) и повторите" if other else "",
            })
    if unknown:
        status = "partial_unknown"
    else:
        status = "ok" if not not_applied else ("partial" if applied or already else "not_applied")
    out: dict[str, Any] = {"status": status, "relation_type": relation_type, "applied": applied,
                           "already_existed": already, "not_applied": not_applied, "unknown": unknown,
                           "verified": not not_applied and not unknown}
    if lost:
        out["note"] = f"ответ на запись потерян ({lost}); результат установлен перечитыванием обеих сторон"
    return out
