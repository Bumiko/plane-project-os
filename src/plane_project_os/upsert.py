"""task_upsert: создать или обновить задачу по внешнему ключу без дублей.

Почему так сложно: Plane CE проверяет ключ и вставляет запись неатомарно (в разведке 12.12
два параллельных POST с одним ключом дали дубль в 12 из 15 попыток), а ответ на POST может
потеряться. Правила:

1. Всё по ключу — под блокировкой ключа (потоки + процессы этого сервера).
2. Писать можно только после ОДНОЗНАЧНОГО ответа точного поиска: FOUND → обновление,
   ABSENT → создание. MISMATCH / ERROR (у Plane 5xx = обычно несколько задач с ключом) → ничего
   не пишем; просмотр проекта — только диагностика (архив и черновики он не видит).
3. Перед POST — запись «pending» в журнале. Ответ потерян → отложенная сверка; не нашли →
   `outcome_unknown`, и любые записи по ключу заблокированы. Снимает блокировку автоматически
   только точный поиск, нашедший задачу; иначе — ОПЕРАТОР (`plane-project-os-admin release`),
   не агент: запоздавший POST может завершиться позже любой проверки.
4. Ключ уже создавал задачу (DONE с id), а точный поиск её не находит → задача удалена или
   её ключ сменили. Не воссоздаём молча: `conflict`, решение — за оператором.
5. Привязка ключ → ID: журнал запоминает ID задачи при первом же её обнаружении по ключу (не
   только при создании). Если потом точный поиск находит по ключу ДРУГУЮ задачу — `conflict` без
   PATCH (перепривязка — решение оператора); если не находит ничего — `conflict` без POST.
6. Обновление: под блокировкой задачи перечитать её, подтвердить ID, ключ и проект, сравнить,
   PATCH только переданных полей, перечитать. Сбой контрольного чтения не скрывает запись.
7. Запись по задаче, ушедшая без подтверждения (тайм-аут, 5xx — любой писатель процесса, см.
   http._mark_uncertain), блокирует новые наши записи по этой задаче на окно
   PLANE_MCP_WRITE_UNCERTAIN_SEC: её поздняя фиксация иначе затёрла бы более новую правку.

Граница: защищены только писатели через этот сервер. Запись в Plane мимо него (веб, другой
MCP, прямой API) блокировок не видит; строгую гарантию дала бы только уникальность в БД Plane.
"""

from __future__ import annotations

import time
from html import escape
import hashlib
from typing import Any, Callable

from plane_project_os import state, history
from plane_project_os.http import OutcomeUnknown, PlaneHTTP, PlaneHTTPError, RateLimited
from plane_project_os.keys import ExtKey, KeyError_, Lookup, find_by_key, scan_project_for_key

FIELDS = ("name", "description_html", "priority", "state", "labels", "assignees", "parent",
          "start_date", "target_date")
SET_FIELDS = ("labels", "assignees")


def description_summary(html):
    from .documents import Content
    parsed = Content(html or "")
    text = parsed.text.replace("\r\n", "\n").replace("\r", "\n")
    return {"text_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "links_sha256": hashlib.sha256(history.encode(parsed.links).encode()).hexdigest()}


PRIORITIES = ("urgent", "high", "medium", "low", "none")
RECONCILE_DELAYS = (2.0, 4.0, 8.0)
OPERATOR_HINT = ("оператор на сервере: plane-project-os-admin show | release "
                 "<project_id> <external_source> <external_id>")
_READ_FAIL = (RateLimited, PlaneHTTPError, OutcomeUnknown, OSError)

_sleep = time.sleep  # подменяется в тестах


def item_lock_name(item_id: str) -> str:
    return f"item:{item_id}"


def _nullish(v: Any) -> bool:
    return v is None or (isinstance(v, str) and v.strip().lower() in ("null", "none"))


def build_fields(name: str = "", description: str = "", description_html: str = "", priority: str = "",
                 state_id: str = "", labels: list[str] | None = None, assignees: list[str] | None = None,
                 parent: str | None = "", start_date: str | None = "", target_date: str | None = "") -> dict:
    """Явно переданные поля. "" / None по умолчанию = не трогать; parent и даты: null очищает."""
    out: dict[str, Any] = {}
    if name:
        out["name"] = name
    if description_html:
        out["description_html"] = description_html
    elif description:
        out["description_html"] = "<p>" + escape(description).replace("\n", "<br/>") + "</p>"
    if priority:
        if priority not in PRIORITIES:
            raise ValueError(f"priority должен быть одним из: {', '.join(PRIORITIES)}")
        out["priority"] = priority
    if state_id:
        out["state"] = state_id
    if labels is not None:
        out["labels"] = list(dict.fromkeys(labels))
    if assignees is not None:
        out["assignees"] = list(dict.fromkeys(assignees))
    for f, v in (("parent", parent), ("start_date", start_date), ("target_date", target_date)):
        if _nullish(v):
            out[f] = None
        elif v:
            out[f] = v
    return out


def compare(requested: dict, item: dict) -> tuple[dict, list[str], list[str]]:
    """(расхождения, проверенные поля, непроверяемые поля)."""
    mismatch: dict = {}
    checked: list[str] = []
    unchecked: list[str] = []
    for f, want in requested.items():
        if f == "description_html":
            checked.append(f)
            actual = description_summary(item.get(f)) if f in item else None
            target = description_summary(want)
            if target != actual:
                mismatch[f] = {"want": target, "have": actual}
            continue
        checked.append(f)
        have = item.get(f)
        if f in SET_FIELDS:
            if set(want or []) != set(have or []):
                mismatch[f] = {"want": sorted(want or []), "have": sorted(have or [])}
        elif (None if _nullish(want) or want == "" else want) != (have or None):
            mismatch[f] = {"want": want, "have": have}
    return mismatch, checked, unchecked


def _brief(item: dict) -> dict:
    return {k: item.get(k) for k in ("id", "sequence_id", "name", "project", "state", "priority", "labels",
                                      "assignees", "parent", "external_source", "external_id", "updated_at")}


def _verdict(status: str, item: dict, requested: dict, **extra: Any) -> dict:
    mismatch, checked, unchecked = compare(requested, item)
    # verified: True — все проверяемые поля совпали; False — есть расхождение; None — проверять было нечего
    verified = (not mismatch) if checked else (False if mismatch else None)
    if "description_html" in requested and "description_html" in item:
        extra.update(description_summary(item["description_html"]))
    return {"status": status, "item": _brief(item), "verified": verified, "mismatch": mismatch,
            "checked_fields": checked, "unchecked_fields": unchecked, **extra}


class Upserter:
    def __init__(self, http: PlaneHTTP, oplog: state.OpLog | None = None, *,
                 before_update: Callable[[dict], dict | None] | None = None, change=None) -> None:
        self.http = http
        self.oplog = oplog or state.OpLog()
        self.before_update = before_update
        self.change = change or {}

    # -- публичное --------------------------------------------------------------------------
    def run(self, key: ExtKey, fields: dict) -> dict:
        with state.locked(key.lock_name):
            op = self.oplog.get(key.lock_name)
            outcome, item, why = find_by_key(self.http, key)

            if op and op.state in (state.PENDING, state.UNKNOWN):
                if outcome == Lookup.FOUND:
                    self.oplog.set(key.lock_name, state.DONE, item["id"], note="сверка: задача найдена")
                    return self._update(key, item["id"], fields, note="прошлая потерянная операция нашлась")
                self.oplog.set(key.lock_name, state.UNKNOWN, note=why)
                return {"status": "outcome_unknown",
                        "reason": "прошлая попытка создать задачу по этому ключу не получила ответа Plane, "
                                  "и задача до сих пор не найдена. Повтор мог бы создать дубль.",
                        "since": op.created_at, "next": "сообщите человеку; " + OPERATOR_HINT}

            if outcome == Lookup.FOUND:
                if op and op.state == state.DONE and op.item_id and op.item_id != item["id"]:
                    return {"status": "conflict", "written": False, "known_item_id": op.item_id,
                            "found_item_id": item["id"],
                            "reason": "по этому ключу журнал знает одну задачу, а Plane нашёл другую — "
                                      "ничего не записано (перепривязка — решение человека)",
                            "next": "сообщите человеку; " + OPERATOR_HINT}
                if not (op and op.state == state.DONE):
                    self.oplog.bind(key.lock_name, item["id"], {"_key": key.as_dict(), "bound": True})
                return self._update(key, item["id"], fields)
            if outcome in (Lookup.MISMATCH, Lookup.ERROR):
                ids, bounds, _complete = scan_project_for_key(self.http, key)
                return {"status": "ambiguous",
                        "reason": "Plane не дал однозначного ответа на поиск по ключу — ничего не записано",
                        "detail": why, "visible_ids_with_key": ids, "bounds": bounds,
                        "next": "вероятны дубли ключа (в т.ч. в архиве или черновиках) — сообщите человеку"}

            # ABSENT
            if op and op.state == state.DONE and op.item_id:
                return self._lost_item(key, op)
            return self._create(key, fields)

    # -- внутреннее -------------------------------------------------------------------------
    def _path(self, key: ExtKey, item_id: str = "") -> str:
        return f"/projects/{key.project_id}/work-items/" + (f"{item_id}/" if item_id else "")

    def _get(self, key: ExtKey, item_id: str) -> dict:
        path = self._path(key, item_id)
        body = self.http.ok(self.http.get(path), "GET", path)
        if not isinstance(body, dict) or body.get("id") != item_id:
            raise PlaneHTTPError(200, str(body)[:200], "GET", path + " (неожиданное тело ответа)")
        return body

    def _lost_item(self, key: ExtKey, op: state.Op) -> dict:
        resp = self.http.get(self._path(key, op.item_id))
        what = ("удалена" if resp.status == 404 else
                "существует, но её внешний ключ изменён" if resp.status == 200 else f"недоступна (HTTP {resp.status})")
        return {"status": "conflict",
                "reason": f"по этому ключу ранее создана задача {op.item_id}; сейчас она {what}. "
                          "Молча создавать новую нельзя — это воссоздание удалённого или дубль.",
                "item_id": op.item_id, "next": "сообщите человеку; " + OPERATOR_HINT}

    def _update(self, key: ExtKey, item_id: str, fields: dict, note: str = "") -> dict:
        changes = {f: v for f, v in fields.items() if f in FIELDS}
        path = self._path(key, item_id)
        with state.locked(item_lock_name(item_id)):
            if wait := state.item_uncertain(item_id):
                return {"status": "busy", "written": False, "item_id": item_id, "retry_after": round(wait),
                        "reason": "прошлое изменение этой задачи ушло без подтверждения и может ещё "
                                  "зафиксироваться — новое изменение затёрлось бы"}
            current = self._get(key, item_id)
            if not key.matches(current):
                return {"status": "conflict", "item_id": item_id, "written": False,
                        "reason": "ключ задачи изменился между поиском и обновлением — ничего не записано"}
            history.record(self.http, current)
            if self.before_update:
                verdict = self.before_update(current)
                if verdict is not None:
                    return verdict
            mismatch, _, unchecked = compare(changes, current)
            # Formatting-only edits are real edits even when text and links match.
            formatting = ("description_html" in changes and changes["description_html"] != current.get("description_html"))
            if not mismatch and not unchecked and not formatting:
                return _verdict("unchanged", current, changes, note=note)
            try:
                resp = self.http.request("PATCH", path, json=changes, write=True)
            except OutcomeUnknown as exc:
                return {"status": "update_outcome_unknown", "item_id": item_id, "reason": str(exc),
                        "retry_after": round(state.UNCERTAIN_WINDOW),
                        "next": "изменение могло пройти. Записи по задаче заблокированы на окно ожидания; "
                                "после него повтор перечитает задачу и применит только расхождения"}
            except RateLimited as exc:
                return {"status": "rate_limited", "retry_after": exc.retry_after, "written": False}
            if resp.status == 409:
                return {"status": "error", "written": False, "detail": resp.body,
                        "reason": "Plane отклонил изменение: конфликт внешнего ключа"}
            self.http.ok(resp, "PATCH", path, 200)
            try:
                fresh = self._get(key, item_id)
            except _READ_FAIL as exc:
                return {"status": "updated_unverified", "item_id": item_id, "written": True,
                        "reason": f"изменение принято Plane, но контрольное чтение не удалось: {exc}"}
            saved = history.after(self.http, fresh, "updated", self.change) if key.matches(fresh) else {}
        out = _verdict("updated", fresh, changes, note=note, **saved)
        if not key.matches(fresh):
            out["verified"] = False
            out["mismatch"]["external_key"] = {"want": [key.source, key.ext_id],
                                               "have": [fresh.get("external_source"), fresh.get("external_id")]}
        return out

    def _create(self, key: ExtKey, fields: dict) -> dict:
        if not fields.get("name"):
            return {"status": "invalid", "reason": "задачи с таким ключом нет, а для создания нужен name"}
        payload = {**{f: v for f, v in fields.items() if f in FIELDS and v is not None},
                   "external_source": key.source, "external_id": key.ext_id}
        path = self._path(key)
        # Не дублируем расшифровки в локальном журнале операций.
        self.oplog.begin(key.lock_name, {**{k: v for k, v in payload.items() if k != "description_html"},
                                         "_key": key.as_dict()})
        try:
            resp = self.http.request("POST", path, json=payload, write=True)
        except RateLimited as exc:
            self.oplog.clear(key.lock_name)  # 429 срабатывает до обработчика — записи не было
            return {"status": "rate_limited", "retry_after": exc.retry_after, "written": False}
        except OutcomeUnknown as exc:
            return self._after_lost_response(key, fields, str(exc))
        if resp.status == 201:
            item_id = resp.body["id"]
            self.oplog.set(key.lock_name, state.DONE, item_id)
            try:
                fresh = self._get(key, item_id)
            except _READ_FAIL as exc:
                return {"status": "created_unverified", "item_id": item_id, "written": True,
                        "reason": f"задача создана, но контрольное чтение не удалось: {exc}"}
            out = _verdict("created", fresh, fields)
            if key.matches(fresh):
                out.update(history.after(self.http, fresh, "created", self.change))
            if not key.matches(fresh):
                out["verified"] = False
                out["mismatch"]["external_key"] = {"want": [key.source, key.ext_id],
                                                   "have": [fresh.get("external_source"), fresh.get("external_id")]}
            return out
        self.oplog.clear(key.lock_name)  # Plane ответил отказом — записи не было
        if resp.status == 409:
            conflict_id = resp.body.get("id") if isinstance(resp.body, dict) else None
            outcome, item, why = find_by_key(self.http, key)
            if outcome == Lookup.FOUND and item["id"] == conflict_id:
                self.oplog.bind(key.lock_name, item["id"], {"_key": key.as_dict(), "bound": True})
                return self._update(key, item["id"], fields, note="создание отклонено (409): задача с ключом уже была")
            return {"status": "ambiguous", "reason": "Plane ответил 409, но точный поиск не подтвердил ту же "
                    "задачу — изменения не применены", "conflict_id": conflict_id, "detail": why}
        raise PlaneHTTPError(resp.status, resp.body, "POST", path)

    def _after_lost_response(self, key: ExtKey, fields: dict, reason: str) -> dict:
        for delay in RECONCILE_DELAYS:
            _sleep(delay)
            try:
                outcome, item, _ = find_by_key(self.http, key)
            except Exception:  # noqa: BLE001 - сверка не должна ронять исход
                continue
            if outcome == Lookup.FOUND:
                self.oplog.set(key.lock_name, state.DONE, item["id"], note="создана, ответ был потерян")
                return _verdict("created", item, fields, note="ответ на создание потерялся; задача найдена сверкой",
                                **history.after(self.http, item, "reconciled", self.change))
            if outcome != Lookup.ABSENT:
                break
        self.oplog.set(key.lock_name, state.UNKNOWN, note=reason)
        return {"status": "outcome_unknown", "reason": f"нет ответа на создание ({reason}); сверка не нашла задачу",
                "next": "записи по этому ключу заблокированы. Сообщите человеку; " + OPERATOR_HINT}


__all__ = ["Upserter", "build_fields", "compare", "ExtKey", "KeyError_", "item_lock_name"]
