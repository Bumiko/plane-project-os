"""Что из официального MCP работает на Plane Community Edition 1.5.1.

Матрица — белый список по паре (инструмент, действие). Всё, чего здесь нет, скрыто от агентов
и отклоняется при вызове. Новое действие или инструмент из обновления upstream тоже окажутся
скрыты, пока их не разберут сюда руками; тест `test_matrix_covers_upstream` упадёт и напомнит.

Источник: прогон read-действий всех инструментов на нашем Plane (12.12.2026), список маршрутов
`api/v1/` из `get_resolver()` и разведка записи на песочнице MCPTEST — см.
`docs/2026-12-12_plane-mcp-audit-architecture.md` в проекте Timeweb.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Kind(str, Enum):
    OK = "ok"  # идёт в upstream как есть
    GUARDED = "guarded"  # идёт в upstream, но шлюз проверяет аргументы / сериализует / сверяет результат
    ADAPTER = "adapter"  # upstream не вызывается: наш адаптер на маршрутах CE
    BLOCKED = "blocked"  # неподдерживаемо или закрыто для агентов: понятная ошибка + альтернатива


@dataclass(frozen=True)
class Support:
    kind: Kind
    why: str = ""
    instead: str = ""
    needs_project: bool = False  # без project_id upstream уходит на маршрут пространства → 404


OK = Support(Kind.OK)
OK_P = Support(Kind.OK, needs_project=True)
GUARD = Support(Kind.GUARDED)
ADAPT = Support(Kind.ADAPTER)


def blocked(why: str, instead: str) -> Support:
    return Support(Kind.BLOCKED, why, instead)


NO_ROUTE = "в публичном API Plane Community Edition 1.5.1 этого маршрута нет"

MATRIX: dict[str, dict[str, Support]] = {
    "page": {
        **{a: Support(Kind.ADAPTER, needs_project=True) for a in ("list", "retrieve", "create", "update")},
        **{a: blocked(NO_ROUTE, "Интерфейс Plane Pages") for a in (
            "archive", "delete", "set_collection", "list_workitem_pages",
            "attach_to_workitem", "detach_from_workitem")},
    },
    "project": {
        "list": OK,
        "retrieve": OK,
        "create": OK,
        "update": OK,
        "archive": OK,
        "unarchive": OK,
        "delete": blocked(
            "удаление проекта целиком закрыто для агентов (общий аккаунт, необратимо)",
            "удалите проект в веб-интерфейсе Plane",
        ),
        "worklog_summary": blocked(NO_ROUTE, "учёт времени есть только в платных редакциях"),
        "get_features": blocked(NO_ROUTE, "project retrieve — включённые функции видны в полях проекта"),
        "update_features": blocked(NO_ROUTE, "модули, циклы и intake включаются в настройках проекта в веб-интерфейсе"),
    },
    "workitem": {
        "list": Support(Kind.GUARDED, needs_project=True),
        "retrieve": OK,
        "retrieve_by_identifier": OK,
        "search": OK,
        "read_description_image": OK,
        "update": GUARD,
        "delete": GUARD,  # под блокировкой задачи: не пересекается с upsert и правкой меток
        "manage_assignee": GUARD,
        "manage_label": GUARD,
        "create": blocked(
            "агенты создают задачи только с внешним ключом, через защиту от дублей",
            "task_upsert(project_id, external_source, external_id, name, ...)",
        ),
        "list_archived": blocked(NO_ROUTE, "архивные задачи видны только в веб-интерфейсе"),
        "count": blocked(NO_ROUTE, "task_search — он возвращает совпадения (count) и число просмотренных задач (scanned)"),
        "archive": blocked(NO_ROUTE, "переведите задачу в состояние группы completed/cancelled; архив — в веб-интерфейсе"),
    },
    "state": {
        "list": OK_P,
        "retrieve": OK_P,
        "create": OK_P,
        "update": OK_P,
        "delete": OK_P,
    },
    "label": {
        "list": OK_P,
        "retrieve": OK_P,
        "create": OK_P,
        "update": OK_P,
        "delete": OK_P,
    },
    "intake": {
        **{a: OK for a in ("list", "retrieve", "delete")},
        # CE создаёт из заявки обычную задачу без внешнего ключа — обход защиты от дублей.
        "create": blocked("создание через intake обходит защиту от дублей (задача без внешнего ключа)",
                          "task_upsert"),
        "update": blocked(NO_ROUTE + " (SDK обращается к отсутствующему маршруту статуса заявки)",
                          "разберите заявку в веб-интерфейсе: Intake"),
    },
    "cycle": {
        **{a: OK for a in ("list", "retrieve", "create", "update", "delete", "list_workitems",
                           "manage_workitems", "transfer_workitems", "archive", "unarchive")},
        "complete": blocked(NO_ROUTE, "cycle update с end_date или перенос задач transfer_workitems"),
    },
    "module": {a: OK for a in ("list", "retrieve", "create", "update", "delete", "list_workitems",
                               "manage_workitems", "archive", "unarchive")},
    "member": {
        **{a: OK for a in ("me", "list_workspace", "list_project", "add_to_project",
                           "change_project_role", "remove_from_project")},
        "list_roles": blocked(NO_ROUTE, "роли в CE фиксированы: 5 гость, 15 участник, 20 админ"),
        "retrieve_role": blocked(NO_ROUTE, "роли в CE фиксированы: 5 гость, 15 участник, 20 админ"),
        "change_workspace_role": blocked(NO_ROUTE, "смените роль в настройках пространства в веб-интерфейсе"),
    },
    "workspace": {
        "retrieve": OK,
        "get_features": blocked(NO_ROUTE, "workspace retrieve"),
        "update_features": blocked(NO_ROUTE, "настройки пространства — в веб-интерфейсе"),
    },
    "workitem_comment": {a: OK for a in ("list", "retrieve", "create", "update", "delete")},
    "workitem_link": {a: OK for a in ("list", "retrieve", "create", "update", "delete")},
    "workitem_activity": {"list": OK, "retrieve": OK},
    "workitem_attachment": {a: OK for a in ("list", "read", "download_url", "upload_from_url", "delete")},
    "workitem_relation": {
        "list": ADAPT,
        "create": ADAPT,
        "delete": blocked(
            "в публичном API CE связь нельзя удалить (маршрут relations/ принимает только GET и POST)",
            "удалите связь в веб-интерфейсе: задача → Relations",
        ),
        "list_definitions": blocked(NO_ROUTE, "типы связей фиксированы: " + ", ".join(
            ("blocking", "blocked_by", "duplicate", "relates_to", "start_after", "start_before",
             "finish_after", "finish_before"))),
        "create_definition": blocked(NO_ROUTE, "свои типы связей есть только в платных редакциях"),
        "update_definition": blocked(NO_ROUTE, "свои типы связей есть только в платных редакциях"),
        "delete_definition": blocked(NO_ROUTE, "свои типы связей есть только в платных редакциях"),
    },
}

# Инструменты upstream, скрытые целиком (по замеру 404 или функции платных редакций).
HIDDEN_TOOLS: dict[str, str] = {
    "customer": "платная функция (404 на CE)",
    "customer_property": "платная функция (404 на CE)",
    "customer_request": "платная функция (404 на CE)",
    "initiative": "платная функция (404 на CE)",
    "milestone": "платная функция (404 на CE)",
    "release": "платная функция (404 на CE)",
    "release_label": "платная функция (404 на CE)",
    "release_tag": "платная функция (404 на CE)",
    "project_estimate": "404 на CE",
    "workitem_type": "платная функция (404 на CE)",
    "workitem_property": "платная функция; upstream превращает 404 в пустой список",
    "workitem_subscriber": "404 на CE",
    "work_log": "учёт времени — платная функция",
    "template": "платная функция",
    "collection": "платная функция (404 на CE)",
    "dashboard": "платная функция (404 на CE)",
    "view": "404 на CE",
    "get_pql_reference": "PQL сервер CE отвергает (400 «not supported on this edition»); фильтры — в task_search",
}

# Пакетные действия: каждый ID — отдельный запрос SDK. Больше MAX_BATCH за вызов не пускаем,
# чтобы один вызов не съел минутный лимит Plane, общий с другими агентами.
BATCH_ARGS = {("module", "manage_workitems"): ("add_ids", "remove_ids"),
              ("cycle", "manage_workitems"): ("add_ids", "remove_ids")}
MAX_BATCH = 10

# Аргументы workitem update, закрытые для агентов.
FORBIDDEN_UPDATE_ARGS = {
    "external_id": "ключ связывает задачу с источником; его смена ломает защиту от дублей",
    "external_source": "ключ связывает задачу с источником; его смена ломает защиту от дублей",
    "is_draft": "CE игнорирует is_draft при изменении — запрос «прошёл бы», ничего не сделав",
    "type_id": "типы задач — платная функция",
}

# Наши инструменты (регистрируются слоем) — всегда видимы.
OWN_TOOLS = ("task_upsert", "task_search", "document_save", "document_read", "document_attach", "task_cite",
             "item_history", "item_restore", "project_review", "project_guide", "page_edit", "page_history",
             "page_restore", "page_attachment", "page_import", "page_index",
                  "page_search", "page_append", "project_brief", "project_current", "task_batch", "document_migrate", "write_check")

# Параметры, которые CE не поддерживает ни в одном действии.
UNSUPPORTED_ARGS = {
    "pql": "PQL и структурные фильтры Plane CE отвергает. Используйте task_search с фильтрами.",
}


def support(tool: str, action: str | None) -> Support | None:
    """Поддержка пары; None — неизвестно матрице (значит, скрыто)."""
    actions = MATRIX.get(tool)
    if actions is None:
        return None
    if action is None:
        return None
    return actions.get(action)


def allowed_actions(tool: str) -> list[str]:
    return [a for a, s in MATRIX.get(tool, {}).items() if s.kind is not Kind.BLOCKED]


def visible_tool(tool: str) -> bool:
    return tool in OWN_TOOLS or bool(allowed_actions(tool))
