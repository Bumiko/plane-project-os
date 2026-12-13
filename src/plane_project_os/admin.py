"""Консоль оператора: неразрешённые операции журнала и их ручное снятие.

Запуск на сервере от имени службы и с её каталогом состояния:
    sudo -u planemcp PLANE_MCP_STATE_DIR=/opt/plane-project-os/state \
        /opt/plane-project-os/current/venv/bin/plane-project-os-admin show
    ... release <project_id> <external_source> <external_id>

`release` снимает неразрешённую операцию (pending/unknown): после него task_upsert снова может
СОЗДАТЬ задачу. Делать это только убедившись, что задачи нет (веб-интерфейс: проект, архив,
черновики, intake). Порог 10 минут от последней неподтверждённой отправки — минимум, понизить
нельзя; время само по себе не доказывает, что исходный запрос не завершится.
`release --done` снимает привязку ключа к задаче (DONE): после удаления задачи или для
перепривязки ключа к другой задаче. Каждое снятие пишется в `admin.log` рядом с журналом.
Сети и учётки Plane утилита не касается — только локальный журнал.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

from plane_project_os import state
from plane_project_os.keys import ExtKey


MIN_AGE_MIN = 10.0


def _row(op: state.Op) -> dict:
    return {"state": op.state, "item_id": op.item_id, "key": op.payload.get("_key"),
            "since": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(op.created_at)),
            "age_min": round((time.time() - op.created_at) / 60, 1), "note": op.note}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="plane-project-os-admin")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sh = sub.add_parser("show", help="операции журнала (по умолчанию — только неразрешённые)")
    sh.add_argument("--all", action="store_true")
    rel = sub.add_parser("release", help="снять блокировку ключа (unknown/pending/done)")
    for a in ("project_id", "external_source", "external_id"):
        rel.add_argument(a)
    rel.add_argument("--done", action="store_true", help="снять привязку DONE (по умолчанию — только pending/unknown)")
    args = ap.parse_args(argv)

    sdir = os.getenv("PLANE_MCP_STATE_DIR", "")
    if not os.path.isabs(sdir) or not os.path.isfile(os.path.join(sdir, "oplog.sqlite3")):
        print("задайте PLANE_MCP_STATE_DIR — абсолютный путь к каталогу состояния службы с существующим "
              "oplog.sqlite3 (на сервере: /opt/plane-project-os/state)", file=sys.stderr)
        return 3
    log = state.OpLog()
    if args.cmd == "show":
        ops = log.all() if args.all else log.unresolved()
        print(json.dumps([_row(o) for o in ops], ensure_ascii=False, indent=2))
        return 0
    key = ExtKey.of(args.project_id, args.external_source, args.external_id)
    with state.locked(key.lock_name):
        op = log.get(key.lock_name)
        if op is None:
            print("по этому ключу в журнале ничего нет")
            return 0
        if op.state == state.DONE and not args.done:
            print(f"ключ привязан к задаче {op.item_id} (DONE). Снять привязку — только с --done.", file=sys.stderr)
            return 2
        if op.state != state.DONE:
            age = (time.time() - op.updated_at) / 60
            if age < MIN_AGE_MIN:
                print(f"последняя неподтверждённая отправка {age:.1f} мин назад (< {MIN_AGE_MIN}): "
                      "исходный запрос ещё может завершиться. Подождите.", file=sys.stderr)
                return 2
        log.clear(key.lock_name)
        with open(os.path.join(sdir, "admin.log"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": time.time(), "released": _row(op)}, ensure_ascii=False) + "\n")
    print(json.dumps({"released": _row(op)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
