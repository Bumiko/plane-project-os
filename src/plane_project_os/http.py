"""Наш HTTP-клиент к публичному API Plane: общий ограничитель скорости и честные исходы.

Plane режет 60 запросов в минуту на токен (`API_KEY_RATE_LIMIT`), а токен у всех агентов
сейчас один. Поэтому КАЖДЫЙ HTTP-запрос этого процесса — и наших адаптеров, и upstream SDK —
проходит через общий ограничитель (по умолчанию 40/мин) и ограничение параллельности:
`install_global_limit()` оборачивает `requests.Session.request` (SDK ходит через него же,
собственные повторы SDK в upstream выключены). Ответ 429 ставит на паузу все запросы процесса.

Граница: ограничитель — на процесс. В проде процесс один (mcp-auth-proxy держит один stdio),
но параллельный тестовый прогон на том же токене расходует тот же лимит Plane.

Исходы, важные для записи:
- 429 — сервер запрос не выполнил (троттлинг DRF срабатывает до обработчика) → `RateLimited`;
- тайм-аут / обрыв соединения / 5xx на записи → `OutcomeUnknown`: запись могла пройти.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

import requests


class PlaneHTTPError(Exception):
    def __init__(self, status: int, body: Any, method: str, path: str) -> None:
        super().__init__(f"HTTP {status} on {method} {path}: {str(body)[:300]}")
        self.status = status
        self.body = body


class RateLimited(Exception):
    def __init__(self, retry_after: float) -> None:
        super().__init__(f"Plane rate limit; retry after {retry_after:.0f}s")
        self.retry_after = retry_after


class OutcomeUnknown(Exception):
    """Запрос на запись ушёл, но подтверждения нет: мог выполниться, а мог и нет."""


@dataclass
class Response:
    status: int
    body: Any


class RateLimiter:
    """Скользящее окно 60 с на процесс + общая пауза после 429."""

    def __init__(self, per_minute: int, clock=time.monotonic, sleep=time.sleep) -> None:
        self.per_minute = per_minute
        self._times: deque[float] = deque()
        self._lock = threading.Lock()
        self._clock = clock
        self._sleep = sleep
        self._paused_until = 0.0

    def pause(self, seconds: float) -> None:
        """После 429: никто в процессе не отправляет запросы, пока не истечёт Retry-After."""
        with self._lock:
            self._paused_until = max(self._paused_until, self._clock() + seconds)

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = self._clock()
                if self._paused_until > now:
                    wait = self._paused_until - now
                else:
                    while self._times and now - self._times[0] >= 60:
                        self._times.popleft()
                    if len(self._times) < self.per_minute:
                        self._times.append(now)
                        return
                    wait = 60 - (now - self._times[0]) + 0.05
            self._sleep(wait)


RATE = RateLimiter(int(os.getenv("PLANE_MCP_RATE_PER_MIN", "40")))
CONCURRENCY = threading.BoundedSemaphore(int(os.getenv("PLANE_MCP_HTTP_CONCURRENCY", "4")))
MAX_RETRY_AFTER = float(os.getenv("PLANE_MCP_MAX_RETRY_AFTER", "15"))

# Исходная отправка requests; тесты подменяют именно её (`http._raw_request`), чтобы учёт
# ограничителем оставался в пути и был измерим.
_raw_request = requests.Session.request
SENT: list[float] = []  # моменты фактической отправки (для тестов бюджета); хранится последние 1000


WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
MAX_PAUSE = 120.0
_ITEM_IN_URL = re.compile(r"/work-items/([0-9a-fA-F-]{36})/")


def _is_plane(url: str) -> bool:
    base = os.getenv("PLANE_BASE_URL", "").rstrip("/")
    return bool(base) and str(url).startswith(base + "/")


def _mark_uncertain(method: str, url: str, why: str) -> None:
    """Запись по задаче ушла без подтверждения: до истечения окна её поздняя фиксация может
    затереть новую правку — помечаем задачу, и все наши писатели по ней ждут (state.item_uncertain)."""
    m = _ITEM_IN_URL.search(str(url))
    if m:
        from plane_project_os import state

        state.mark_item_uncertain(m.group(1), f"{method} без подтверждения: {why}")


def _limited_request(self, method, url, *args, **kwargs):
    """Каждая фактическая отправка к Plane — через ограничитель; запись — без автопереходов (3xx),
    иначе requests сам переотправил бы тело, а учёт увидел бы один запрос."""
    if not _is_plane(url):
        return _raw_request(self, method, url, *args, **kwargs)
    write = str(method).upper() in WRITE_METHODS
    if write:
        kwargs["allow_redirects"] = False
    with CONCURRENCY:  # сначала место в очереди, потом списание: время списания ≈ время отправки
        RATE.acquire()
        SENT.append(time.monotonic())
        del SENT[:-1000]
        try:
            resp = _raw_request(self, method, url, *args, **kwargs)
        except (requests.Timeout, requests.ConnectionError) as exc:
            if write:
                _mark_uncertain(method, url, exc.__class__.__name__)
            raise
        status = getattr(resp, "status_code", 0)
        if status == 429:  # пауза ставится ДО освобождения слота: следующий запрос её уже увидит
            RATE.pause(min(_retry_after(resp), MAX_PAUSE))
        elif write and status >= 500:
            _mark_uncertain(method, url, f"HTTP {status}")
    return resp


def install_global_limit() -> None:
    """Идемпотентно: все запросы requests к Plane в процессе — через ограничитель."""
    if requests.Session.request is not _limited_request:
        requests.Session.request = _limited_request


install_global_limit()


def _retry_after(resp: requests.Response) -> float:
    try:
        return max(1.0, float(resp.headers.get("Retry-After", "")))
    except (TypeError, ValueError):
        return 60.0


class PlaneHTTP:
    def __init__(self, base_url: str, workspace: str, headers: dict[str, str], *, timeout: float = 20.0,
                 session: Any = None) -> None:
        self.root = base_url.rstrip("/") + "/api/v1/workspaces/" + workspace
        self.workspace = workspace
        self.headers = {"Content-Type": "application/json", **headers}
        self.timeout = timeout
        self.session = session or requests.Session()

    @classmethod
    def from_context(cls) -> "PlaneHTTP":
        """Те же адрес, учётка и пространство, что у upstream в этом подключении."""
        from plane_mcp.client import get_plane_client_context

        client, workspace = get_plane_client_context()
        cfg = client.config
        headers = {"X-Api-Key": cfg.api_key} if cfg.api_key else {"Authorization": f"Bearer {cfg.access_token}"}
        # В SDK base_path уже оканчивается на /api/v1; api_root — адрес без версии.
        origin = getattr(cfg, "api_root", None) or cfg.base_path.removesuffix("/api/v1")
        return cls(origin, workspace, headers)

    def request(self, method: str, path: str, *, params: dict | None = None, json: Any = None,
                write: bool = False) -> Response:
        """Один запрос. Чтение: один повтор при сбое сети и короткий 429. Запись: без повторов."""
        attempts = 1 if write else 2
        for attempt in range(attempts):
            try:  # учёт и параллельность — в install_global_limit()
                resp = self.session.request(method, self.root + path, headers=self.headers, params=params,
                                            json=json, timeout=self.timeout)
            except (requests.Timeout, requests.ConnectionError) as exc:
                if write:
                    raise OutcomeUnknown(f"{method} {path}: {exc.__class__.__name__}") from exc
                if attempt + 1 < attempts:
                    continue
                raise
            if resp.status_code == 429:
                wait = _retry_after(resp)
                if attempt + 1 < attempts and wait <= MAX_RETRY_AFTER:
                    time.sleep(wait)
                    continue
                raise RateLimited(wait)
            if write and resp.status_code >= 500:
                raise OutcomeUnknown(f"{method} {path}: HTTP {resp.status_code}")
            try:
                body = resp.json() if resp.content else None
            except ValueError:
                body = resp.text
            return Response(resp.status_code, body)
        raise RuntimeError("unreachable")

    def get(self, path: str, **params: Any) -> Response:
        return self.request("GET", path, params={k: v for k, v in params.items() if v not in (None, "")} or None)

    def ok(self, resp: Response, method: str, path: str, *expected: int) -> Any:
        if resp.status in (expected or (200,)):
            return resp.body
        raise PlaneHTTPError(resp.status, resp.body, method, path)
