"""Скачивание файла по внешней HTTPS-ссылке для page_import и page_attachment.

Отдельно от requests и PlaneHTTP: ни заголовков Plane, ни cookies, ни прокси из окружения.
Каждый адрес DNS-ответа проверяется до подключения, подключение идёт к проверенному IP
(без повторного DNS), сертификат сверяется по имени. Переходы — вручную, каждый проверяется
заново. URL целиком (особенно query) никуда не выводится: в причинах только хост.
"""
from __future__ import annotations

import http.client
import ipaddress
import os
import re
import socket
import ssl
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import quote, unquote, urljoin, urlsplit

from .files import MAX_FILE, TYPES

PORT = 443
MAX_REDIRECTS = 5
DEADLINE = float(os.getenv("PLANE_MCP_FETCH_DEADLINE", "45"))
SOCKET_TIMEOUT = 15.0
RETRY_AFTER = 15
AGENT = "plane-project-os"
_SLOTS = threading.BoundedSemaphore(2)
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_MIMES = {"application/pdf": ".pdf", "text/plain": ".txt", "text/markdown": ".md", "text/csv": ".csv",
          "image/png": ".png", "image/jpeg": ".jpg", TYPES["docx"]: ".docx", TYPES["xlsx"]: ".xlsx"}
_SIGNATURES = {"pdf": None, "png": b"\x89PNG\r\n\x1a\n", "jpg": b"\xff\xd8\xff", "jpeg": b"\xff\xd8\xff",
               "docx": b"PK\x03\x04", "xlsx": b"PK\x03\x04"}


class FetchError(Exception):
    """Отказ загрузчика. reason содержит только хост, никогда не URL, query или тело."""

    def __init__(self, code: str, reason: str, **extra) -> None:
        super().__init__(code)
        self.code, self.reason, self.extra = code, reason, extra

    def payload(self) -> dict:
        return {"status": "busy" if self.code == "busy" else "fetch_failed", "code": self.code,
                "reason": self.reason, "written": False, "verified": False, **self.extra}


@dataclass
class Fetched:
    data: bytes
    filename: str
    host: str
    mime: str = ""
    headers: dict = field(default_factory=dict)
    path: str = ""


@dataclass
class Target:
    host: str          # ASCII (IDNA) имя или IP-литерал
    path: str          # путь с query, без фрагмента
    url: str           # нормализованный URL — только для urljoin, не выводить

    @property
    def origin(self) -> str:
        return "https://" + self.host


def short(url: str) -> str:
    """scheme://host/… — для истории и подсказок. Никакого пути и query."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return "…"
    return f"{parts.scheme}://{host}/…" if host else "…"


def host_of(url: str) -> str:
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


def parse(url) -> Target:
    if not isinstance(url, str) or not url or len(url) > 4096:
        raise FetchError("invalid_url", "нужна ссылка https:// до 4096 символов")
    if re.search(r"[\x00-\x20\x7f]", url):
        raise FetchError("invalid_url", "ссылка содержит пробелы или управляющие символы")
    try:
        parts = urlsplit(url)
        port = parts.port
        host = parts.hostname
    except ValueError:
        raise FetchError("invalid_url", "ссылку не удалось разобрать") from None
    if parts.scheme.lower() != "https":
        raise FetchError("insecure_url", "поддерживаются только ссылки https://")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise FetchError("invalid_url", "ссылка с логином или паролем не принимается")
    if not host:
        raise FetchError("invalid_url", "в ссылке нет хоста")
    if port not in (None, 443):
        raise FetchError("port_not_allowed", f"{host}: разрешён только порт 443")
    try:
        ipaddress.ip_address(host)
        ascii_host = host
    except ValueError:
        try:
            ascii_host = host.rstrip(".").encode("idna").decode("ascii").lower()
        except UnicodeError:
            raise FetchError("invalid_url", "имя хоста не удалось преобразовать (IDNA)") from None
        if not re.fullmatch(r"[a-z0-9.-]{1,253}", ascii_host):
            raise FetchError("invalid_url", "недопустимое имя хоста")
    path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if parts.query:
        path += "?" + quote(parts.query, safe="/%:@!$&'()*+,;=-._~?")
    netloc = f"[{ascii_host}]" if ":" in ascii_host else ascii_host
    return Target(ascii_host, path, f"https://{netloc}{path}")


def _embedded(ip):
    """Адреса IPv4, спрятанные в IPv6: mapped, 6to4, Teredo, NAT64."""
    if ip.version != 6:
        return []
    out = []
    if ip.ipv4_mapped:
        out.append(ip.ipv4_mapped)
    if ip.sixtofour:
        out.append(ip.sixtofour)
    if ip.teredo:
        out.extend(ip.teredo)
    if ip in _NAT64:
        out.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return out


def public(ip) -> bool:
    ip = ipaddress.ip_address(str(ip).split("%")[0])
    for one in [ip, *_embedded(ip)]:
        if not one.is_global or one.is_multicast or one.is_reserved or one.is_private or one.is_loopback \
                or one.is_link_local or one.is_unspecified:
            return False
    return True


def own(ip) -> bool:
    """Адрес этой машины (через него обходится межсетевой экран): bind на него удаётся."""
    ip = ipaddress.ip_address(str(ip).split("%")[0])
    family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as s:
            s.bind((str(ip), 0))
        return True
    except OSError:
        return False


def allowed(ip) -> bool:
    return public(ip) and not own(ip)


def resolve(host: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, PORT, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise FetchError("dns_failed", f"{host}: имя не найдено") from None
    ips = list(dict.fromkeys(info[4][0] for info in infos))
    if not ips:
        raise FetchError("dns_failed", f"{host}: имя не найдено")
    return ips


def checked_addresses(host: str) -> list[str]:
    """Все адреса ответа DNS, только если каждый из них публичный. IPv4 первыми."""
    ips = resolve(host)
    if not all(allowed(ip) for ip in ips):
        raise FetchError("blocked_address", f"{host}: адрес внутренний или служебный, загрузка запрещена")
    return sorted(ips, key=lambda ip: ":" in ip)


def checked_address(host: str) -> str:
    return checked_addresses(host)[0]


def context() -> ssl.SSLContext:
    return ssl.create_default_context()


class Watchdog:
    """Общий дедлайн: по истечении закрывает текущий сокет, обрывая и медленные заголовки, и тело."""

    def __init__(self, seconds: float) -> None:
        self.end = time.monotonic() + seconds
        self.expired = False
        self._sock = None
        self._lock = threading.Lock()
        self._timer = threading.Timer(seconds, self._fire)
        self._timer.daemon = True
        self._timer.start()

    def _fire(self):
        with self._lock:
            self.expired = True
            if self._sock is not None:
                try:
                    # Мимо SSLSocket.shutdown: тот сбросил бы TLS-состояние и отдал бы сырые байты.
                    socket.socket.shutdown(self._sock, socket.SHUT_RDWR)
                except OSError:
                    pass

    def attach(self, sock):
        with self._lock:
            self._sock = sock
            if self.expired:
                raise FetchError("timeout", "превышено общее время загрузки")

    def left(self) -> float:
        return self.end - time.monotonic()

    def cancel(self):
        self._timer.cancel()


def _connect(target: Target, dog: Watchdog) -> ssl.SSLSocket:
    ips = checked_addresses(target.host)  # один DNS-запрос на переход, дальше только эти адреса
    for n, ip in enumerate(ips):
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        raw = socket.socket(family, socket.SOCK_STREAM)
        try:
            dog.attach(raw)
            raw.settimeout(max(0.5, min(SOCKET_TIMEOUT, dog.left())))
            try:
                raw.connect((ip, PORT))
            except OSError:
                if n + 1 < len(ips) and not dog.expired:
                    raw.close()
                    continue
                raise
            if ipaddress.ip_address(raw.getpeername()[0].split("%")[0]) != ipaddress.ip_address(ip):
                raise FetchError("blocked_address", f"{target.host}: подключение ушло на другой адрес")
            tls = context().wrap_socket(raw, server_hostname=target.host, suppress_ragged_eofs=False)
            dog.attach(tls)
            return tls
        except BaseException:
            raw.close()
            raise
    raise FetchError("network", f"{target.host}: сбой соединения")


def _response(target: Target, method: str, headers: dict, body: bytes | None, dog: Watchdog):
    sock = _connect(target, dog)
    conn = http.client.HTTPSConnection(target.host, PORT, context=context(), timeout=SOCKET_TIMEOUT)
    conn.sock = sock  # уже проверенное соединение: http.client не будет резолвить имя сам
    conn.putrequest(method, target.path, skip_accept_encoding=True)
    for k, v in {"User-Agent": AGENT, "Accept": "*/*", "Accept-Encoding": "identity", "Connection": "close",
                 **headers}.items():
        conn.putheader(k, v)
    if body is not None:
        conn.putheader("Content-Length", str(len(body)))
    conn.endheaders(body)
    return conn, conn.getresponse()


def _status_error(host: str, status: int) -> FetchError:
    known = {401: ("unauthorized", "требуется вход"), 403: ("forbidden", "доступ запрещён"),
             404: ("not_found", "файл не найден"), 429: ("remote_rate_limited", "источник ограничил частоту")}
    code, why = known.get(status, ("http_error", f"источник ответил HTTP {status}"))
    return FetchError(code, f"{host}: {why}", http_status=status)


def _read(resp, host: str, dog: Watchdog) -> bytes:
    if (resp.getheader("Content-Encoding") or "identity").strip().lower() not in ("", "identity"):
        raise FetchError("compressed_response", f"{host}: источник прислал сжатый ответ, нужен файл как есть")
    length = resp.getheader("Content-Length")
    expected = None
    if length is not None:
        if not length.strip().isdigit():
            raise FetchError("bad_response", f"{host}: некорректный Content-Length")
        expected = int(length)
        if expected > MAX_FILE:
            raise FetchError("too_large", f"{host}: файл больше 5 МиБ")
    chunks, size = [], 0
    while size <= MAX_FILE:
        chunk = resp.read(min(65536, MAX_FILE + 1 - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    if size > MAX_FILE:
        raise FetchError("too_large", f"{host}: файл больше 5 МиБ")
    data = b"".join(chunks)
    if expected is not None and len(data) != expected:
        raise FetchError("truncated", f"{host}: передача оборвалась")
    return data


def request(url: str, *, method: str = "GET", headers: dict | None = None, body: bytes | None = None,
            follow: bool = True, hosts: set[str] | None = None, deadline: float | None = None) -> Fetched:
    """Один запрос с ручными переходами. hosts ограничивает допустимые хосты (для токенов Google)."""
    headers = dict(headers or {})
    target = parse(url)
    host = target.host
    if not _SLOTS.acquire(blocking=False):
        raise FetchError("busy", "уже идут две загрузки, повторите позже", retry_after=RETRY_AFTER)
    dog = Watchdog(deadline or DEADLINE)
    try:
        seen = {target.url}
        for _hop in range(MAX_REDIRECTS + 1):
            host = target.host
            if hosts is not None and host not in hosts:
                raise FetchError("host_not_allowed", f"{host}: хост не разрешён для этого запроса")
            conn, resp = _response(target, method, headers, body, dog)
            try:
                if resp.status in (301, 302, 303, 307, 308):
                    location = resp.getheader("Location")
                    if not follow or "Authorization" in headers:
                        raise FetchError("redirect_refused", f"{host}: переход не разрешён для этого запроса")
                    if not location:
                        raise FetchError("bad_response", f"{host}: переход без адреса")
                    nxt = urljoin(target.url, location.strip())
                    if urlsplit(nxt).scheme.lower() != "https":
                        raise FetchError("insecure_redirect", f"{host}: переход на незащищённый адрес")
                    target = parse(nxt)
                    if target.url in seen:
                        raise FetchError("redirect_loop", f"{host}: переходы зациклились")
                    seen.add(target.url)
                    if resp.status == 303:
                        method, body = "GET", None
                    continue
                if resp.status != 200:
                    raise _status_error(host, resp.status)
                data = _read(resp, host, dog)
                info = {k.lower(): v for k, v in resp.getheaders()}
                return Fetched(data=data, filename="", host=host, headers=info, path=target.path,
                               mime=(info.get("content-type") or "").split(";")[0].strip().lower())
            finally:
                conn.close()
        raise FetchError("too_many_redirects", f"{host}: больше {MAX_REDIRECTS} переходов")
    except FetchError as exc:
        if dog.expired and exc.code not in ("too_large",):
            raise FetchError("timeout", f"{host}: превышено общее время загрузки") from None
        raise
    except (http.client.IncompleteRead, ssl.SSLEOFError):
        if dog.expired:
            raise FetchError("timeout", f"{host}: превышено общее время загрузки") from None
        raise FetchError("truncated", f"{host}: передача оборвалась") from None
    except TimeoutError:
        raise FetchError("timeout", f"{host}: источник не ответил вовремя") from None
    except ssl.SSLCertVerificationError:
        raise FetchError("tls_failed", f"{host}: сертификат не подтверждён") from None
    except (OSError, http.client.HTTPException, ValueError):
        if dog.expired:
            raise FetchError("timeout", f"{host}: превышено общее время загрузки") from None
        raise FetchError("network", f"{host}: сбой соединения") from None
    finally:
        dog.cancel()
        _SLOTS.release()


def _disposition(value: str) -> str:
    """Имя из Content-Disposition: filename* (RFC 5987) важнее filename."""
    if not value:
        return ""
    star = re.search(r"filename\*\s*=\s*([\w-]*)'[^']*'([^;\s]+)", value, re.I)
    if star:
        try:
            return unquote(star.group(2), encoding=star.group(1) or "utf-8", errors="strict")
        except (LookupError, UnicodeDecodeError):
            pass
    plain = re.search(r'filename\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^;\s]+))', value, re.I)
    if not plain:
        return ""
    return plain.group(1) if plain.group(1) is not None else plain.group(2)


def clean_name(name: str) -> str:
    name = re.sub(r'[/\\:\x00-\x1f\x7f"<>|?*]', "_", name or "").strip(" .")
    if len(name.encode()) > 200:
        stem, dot, ext = name.rpartition(".")
        ext = ("." + ext) if dot and len(ext) <= 5 else ""
        base = (stem if ext else name).encode()[:200 - len(ext.encode())].decode("utf-8", "ignore")
        name = base + ext
    return name


def name_for(fetched: Fetched, url_path: str, explicit: str = "") -> str:
    if explicit:
        return explicit
    name = _disposition(fetched.headers.get("content-disposition", ""))
    if not name:
        name = unquote(url_path.split("?")[0].rstrip("/").rpartition("/")[2])
    name = clean_name(name)
    if name.rpartition(".")[2].lower() not in TYPES or "." not in name:
        ext = _MIMES.get(fetched.mime)
        if ext and name:
            name = clean_name(name + ext)
        elif ext:
            name = "download" + ext
    if not name or "." not in name or name.rpartition(".")[2].lower() not in TYPES:
        raise FetchError("filename_required", f"{fetched.host}: не удалось определить имя и тип файла, передайте filename")
    return name


def looks_html(data: bytes, mime: str) -> bool:
    head = data[:512].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    return mime in ("text/html", "application/xhtml+xml") or head.startswith(b"<!doctype html") \
        or head.startswith(b"<html")


def verify_signature(data: bytes, filename: str, host: str) -> None:
    ext = filename.rpartition(".")[2].lower()
    if ext == "pdf":
        ok = b"%PDF-" in data[:1024]
    elif ext in _SIGNATURES:
        ok = data.startswith(_SIGNATURES[ext])
    else:
        ok = b"\x00" not in data
    if not ok:
        raise FetchError("signature_mismatch", f"{host}: содержимое не похоже на файл .{ext}")


def download(url: str, filename: str = "", *, html_hint: str = "") -> Fetched:
    """Скачать файл по ссылке: имя, HTML-проверка и сигнатура."""
    result = request(url)
    if not result.data:
        raise FetchError("empty_file", f"{result.host}: файл пустой")
    if looks_html(result.data, result.mime):
        raise FetchError("html_instead_of_file", f"{result.host}: вместо файла пришла веб-страница. "
                         + (html_hint or "Нужна прямая ссылка на файл без входа (кнопка «Скачать» или raw)."))
    result.filename = name_for(result, result.path, filename)
    verify_signature(result.data, result.filename, result.host)
    return result
