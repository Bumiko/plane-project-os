"""Состояние на диске: блокировки по ключу и журнал операций записи.

Блокировка двухслойная: `threading.Lock` (FastMCP выполняет инструменты в пуле потоков одного
процесса) + `flock` на файл (на случай нескольких процессов MCP на сервере). На Windows `fcntl`
нет — работает только первый слой; это для локальных тестов.

Журнал операций (sqlite) переживает перезапуск: запись «pending» делается ДО отправки POST.
Если ответ потерян, операция остаётся неразрешённой, и повторная запись по этому ключу
заблокирована, пока сверка не найдёт задачу или человек явно не разрешит повтор.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]


def state_dir() -> Path:
    """Каталог журнала и блокировок. В проде — обязательно абсолютный путь вне каталога релиза
    (проверяется при старте в __main__), иначе релизы и процессы разойдутся по разным журналам."""
    path = Path(os.getenv("PLANE_MCP_STATE_DIR", "./.plane-mcp-state"))
    path.mkdir(parents=True, exist_ok=True)
    return path


_registry_lock = threading.Lock()
_thread_locks: dict[str, threading.Lock] = {}


def _thread_lock(key: str) -> threading.Lock:
    with _registry_lock:
        return _thread_locks.setdefault(key, threading.Lock())


@contextlib.contextmanager
def locked(key: str, timeout: float = 60.0) -> Iterator[None]:
    """Эксклюзивный доступ к ключу для всех потоков и процессов этого сервера."""
    deadline = time.monotonic() + timeout  # один дедлайн на оба слоя
    tl = _thread_lock(key)
    if not tl.acquire(timeout=timeout):
        raise TimeoutError(f"lock busy: {key}")
    try:
        if fcntl is None:
            yield
            return
        digest = hashlib.sha256(key.encode()).hexdigest()[:32]
        lock_dir = state_dir() / "locks"
        lock_dir.mkdir(exist_ok=True)
        with open(lock_dir / digest, "w") as fh:
            while True:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"lock busy: {key}") from None
                    time.sleep(0.05)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        tl.release()


# --- журнал операций ---------------------------------------------------------------------

PENDING = "pending"  # POST отправляется / отправлен, ответа ещё нет
UNKNOWN = "unknown"  # ответа не было, сверка задачу не нашла — исход неизвестен
DONE = "done"


@dataclass
class Op:
    key: str
    state: str
    item_id: str | None
    payload: dict
    created_at: float
    updated_at: float
    note: str


class OpLog:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (state_dir() / "oplog.sqlite3")
        with self._db() as db:
            db.execute(
                "create table if not exists ops (key text primary key, state text not null, item_id text,"
                " payload text not null, created_at real not null, updated_at real not null, note text default '')"
            )

    @contextlib.contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30)
        try:
            with db:
                yield db
        finally:
            db.close()

    def get(self, key: str) -> Op | None:
        with self._db() as db:
            row = db.execute("select key,state,item_id,payload,created_at,updated_at,note from ops where key=?",
                             (key,)).fetchone()
        if not row:
            return None
        return Op(row[0], row[1], row[2], json.loads(row[3]), row[4], row[5], row[6] or "")

    def begin(self, key: str, payload: dict) -> None:
        now = time.time()
        with self._db() as db:
            db.execute(
                "insert into ops(key,state,item_id,payload,created_at,updated_at,note) values(?,?,?,?,?,?,'')"
                " on conflict(key) do update set state=excluded.state, item_id=null, payload=excluded.payload,"
                " created_at=excluded.created_at, updated_at=excluded.updated_at, note=''",
                (key, PENDING, None, json.dumps(payload, ensure_ascii=False), now, now),
            )

    def bind(self, key: str, item_id: str, payload: dict) -> None:
        """Запомнить, что ключ указывает на существующую задачу (найдена, а не создана нами)."""
        self.begin(key, payload)
        self.set(key, DONE, item_id, note="привязка к найденной задаче")

    def set(self, key: str, state: str, item_id: str | None = None, note: str = "") -> None:
        with self._db() as db:
            db.execute("update ops set state=?, item_id=coalesce(?, item_id), note=?, updated_at=? where key=?",
                       (state, item_id, note, time.time(), key))

    def clear(self, key: str) -> None:
        with self._db() as db:
            db.execute("delete from ops where key=?", (key,))

    def all(self) -> list[Op]:
        with self._db() as db:
            rows = db.execute("select key from ops order by updated_at desc").fetchall()
        return [op for (k,) in rows if (op := self.get(k))]

    def unresolved(self) -> list[Op]:
        with self._db() as db:
            rows = db.execute("select key from ops where state in (?,?)", (PENDING, UNKNOWN)).fetchall()
        return [op for (k,) in rows if (op := self.get(k))]


# --- неопределённые записи по задаче ------------------------------------------------------

UNCERTAIN_WINDOW = float(os.getenv("PLANE_MCP_WRITE_UNCERTAIN_SEC", "120"))


def _item_key(item_id: str) -> str:
    return f"uncertain-item:{item_id}"


def mark_item_uncertain(item_id: str, note: str) -> None:
    """Запись по задаче без подтверждения (тайм-аут, обрыв, 5xx). Хранится на диске — переживает
    перезапуск. Пока окно не истекло, наши писатели по этой задаче получают `busy`."""
    OpLog().begin(_item_key(item_id), {"item_id": item_id})
    OpLog().set(_item_key(item_id), UNKNOWN, item_id, note=note)


def item_uncertain(item_id: str) -> float:
    """Сколько секунд ещё ждать (0 — можно писать). Окно считается от последней неподтверждённой записи."""
    log = OpLog()
    op = log.get(_item_key(item_id))
    if not op:
        return 0.0
    left = UNCERTAIN_WINDOW - (time.time() - op.updated_at)
    if left <= 0:
        log.clear(_item_key(item_id))
        return 0.0
    return left
