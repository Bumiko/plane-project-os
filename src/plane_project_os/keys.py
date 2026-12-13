"""Поиск задачи по внешнему ключу (external_source + external_id) на Plane CE.

Как ведёт себя CE 1.5.1 (разведка 12.12):
- обе части ключа → 200 и ОДИН объект (не страница), 404 если нет;
- только одна часть → фильтр молча игнорируется, приходит обычный список всех задач.
Поэтому требуем обе непустые части и сверяем, что ключ и проект в ответе совпали с запросом.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from plane_project_os.http import PlaneHTTP, PlaneHTTPError


class KeyError_(ValueError):
    """Неполный или некорректный внешний ключ."""


@dataclass(frozen=True)
class ExtKey:
    project_id: str
    source: str
    ext_id: str

    @classmethod
    def of(cls, project_id: str, source: str | None, ext_id: str | None) -> "ExtKey":
        missing = [n for n, v in (("project_id", project_id), ("external_source", source),
                                  ("external_id", ext_id)) if not (v or "").strip()]
        if missing:
            raise KeyError_(
                "внешний ключ требует обе части и проект; не хватает: " + ", ".join(missing)
                + ". Plane молча игнорирует неполный ключ и вернул бы все задачи проекта."
            )
        return cls(project_id.strip(), source.strip(), ext_id.strip())  # type: ignore[union-attr]

    @property
    def lock_name(self) -> str:
        """Однозначное имя: части ключа могут содержать любые символы, поэтому — хэш JSON-массива."""
        raw = json.dumps([self.project_id, self.source, self.ext_id], ensure_ascii=False)
        return "wi:" + hashlib.sha256(raw.encode()).hexdigest()

    def as_dict(self) -> dict[str, str]:
        return {"project_id": self.project_id, "external_source": self.source, "external_id": self.ext_id}

    def matches(self, item: dict[str, Any]) -> bool:
        return (
            str(item.get("project") or item.get("project_id")) == self.project_id
            and str(item.get("external_source")) == self.source
            and str(item.get("external_id")) == self.ext_id
        )


class Lookup:
    FOUND = "found"
    ABSENT = "absent"  # точный поиск ответил 404 — это НЕ доказательство, что задачи нет нигде
    MISMATCH = "mismatch"  # пришёл объект с другим ключом/проектом
    ERROR = "error"  # 5xx на точном поиске: в т.ч. так выглядят дубли (`.get()` → MultipleObjectsReturned)


def find_by_key(http: PlaneHTTP, key: ExtKey) -> tuple[str, dict[str, Any] | None, str]:
    """(исход, объект, пояснение). Только чтение."""
    path = f"/projects/{key.project_id}/work-items/"
    resp = http.get(path, external_id=key.ext_id, external_source=key.source)
    if resp.status == 404:
        return Lookup.ABSENT, None, "точный поиск по ключу: 404"
    if resp.status >= 500:
        return Lookup.ERROR, None, f"точный поиск по ключу: HTTP {resp.status} (возможны дубли ключа)"
    if resp.status != 200:
        raise PlaneHTTPError(resp.status, resp.body, "GET", path)
    body = resp.body
    if isinstance(body, dict) and "results" in body:
        return Lookup.MISMATCH, None, "Plane вернул список вместо одного объекта — фильтр по ключу не сработал"
    if not isinstance(body, dict) or not key.matches(body):
        return Lookup.MISMATCH, None, "объект в ответе не совпал по ключу или проекту"
    return Lookup.FOUND, body, ""


def scan_project_for_key(http: PlaneHTTP, key: ExtKey, max_pages: int = 20) -> tuple[list[str], str, bool]:
    """Диагностика дублей: постраничный просмотр видимых задач проекта.

    Границы: обычный список не включает архив, черновики и триаж (intake), поэтому
    пустой результат не доказывает уникальность.
    """
    path = f"/projects/{key.project_id}/work-items/"
    ids: list[str] = []
    cursor = None
    pages = 0
    while pages < max_pages:
        resp = http.get(path, per_page=100, cursor=cursor, fields="id,external_id,external_source")
        body = http.ok(resp, "GET", path)
        ids += [r["id"] for r in body.get("results", [])
                if r.get("external_id") == key.ext_id and r.get("external_source") == key.source]
        pages += 1
        if not body.get("next_page_results"):
            return ids, "просмотрены все видимые задачи проекта (без архива, черновиков и intake)", True
        if not body.get("next_cursor") or body["next_cursor"] == cursor:
            return ids, "Plane обещал продолжение без нового курсора — просмотр неполный", False
        cursor = body["next_cursor"]
    return ids, f"просмотрено только {pages} стр. по 100 — проект больше, проверка неполная", False
