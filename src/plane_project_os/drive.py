"""Файлы Google Drive по drive_file_id или ссылке drive.google.com / docs.google.com.

Без настройки — только файлы, открытые по ссылке, через обычный загрузчик. С переменной
PLANE_MCP_DRIVE_CREDENTIALS (абсолютный путь к JSON сервисного аккаунта) — Drive API
с правом drive.readonly. Токен уходит только на googleapis.com, без переходов.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from . import fetch
from .fetch import FetchError
from .files import MAX_FILE

HOSTS = {"drive.google.com", "docs.google.com"}
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/drive/v3/files/"
API_HOSTS = {"www.googleapis.com", "oauth2.googleapis.com"}
SCOPE = "https://www.googleapis.com/auth/drive.readonly"
PUBLIC = "https://drive.usercontent.google.com/download"
ID = re.compile(r"[A-Za-z0-9_-]{10,200}")
NATIVE = ("document", "spreadsheets", "presentation", "forms", "drawings")
_token: dict = {}
_lock = threading.Lock()


def is_drive(url: str) -> bool:
    return fetch.host_of(url) in HOSTS


def native_error() -> FetchError:
    return FetchError("drive_native_document", "Google Docs/Sheets/Slides нельзя скачать как файл. Экспортируйте "
                      "документ в PDF, DOCX или TXT (Файл → Скачать) и передайте экспорт.")


def locate(url: str = "", file_id: str = "") -> tuple[str, str]:
    """(ID, resourcekey) из drive_file_id или ссылки Drive."""
    if file_id:
        if not ID.fullmatch(file_id):
            raise FetchError("invalid_drive_id", "drive_file_id: ожидается ID файла Google Drive")
        return file_id, ""
    parts = urlsplit(url)
    query = parse_qs(parts.query)
    key = (query.get("resourcekey") or [""])[0]
    segments = [s for s in parts.path.split("/") if s]
    if parts.hostname == "docs.google.com" and segments and segments[0] in NATIVE:
        raise native_error()
    found = ""
    if "d" in segments and segments.index("d") + 1 < len(segments):
        found = segments[segments.index("d") + 1]
    elif query.get("id"):
        found = query["id"][0]
    if not ID.fullmatch(found or ""):
        raise FetchError("invalid_drive_id", "в ссылке Drive не найден ID файла (file/d/ID, open?id=, uc?id=)")
    if key and not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", key):
        raise FetchError("invalid_drive_id", "некорректный resourcekey в ссылке Drive")
    return found, key


def access_error(email: str = "") -> FetchError:
    step = (f"Владельцу: откройте файл в Drive → «Настройки доступа» → добавьте {email} как «Читатель» "
            "(или расшарьте папку)." if email else
            "Владельцу: «Настройки доступа» → «Все, у кого есть ссылка» → «Читатель», либо приложите файл "
            "к странице, либо включите сервисный аккаунт Drive на сервере MCP.")
    return FetchError("drive_access_required", "Google Drive не отдал файл без входа. " + step)


def _credentials():
    path = os.getenv("PLANE_MCP_DRIVE_CREDENTIALS", "")
    if not path:
        return None
    bad = FetchError("drive_misconfigured", "ключ сервисного аккаунта Drive на сервере не читается; "
                     "сообщите владельцу сервера")
    if not os.path.isabs(path):
        raise bad
    try:
        with open(path, encoding="utf-8") as f:
            info = json.load(f)
        if info.get("type") != "service_account" or info.get("token_uri", TOKEN_URL) != TOKEN_URL:
            raise ValueError
        if not (isinstance(info.get("client_email"), str) and isinstance(info.get("private_key"), str)):
            raise ValueError
    except (OSError, ValueError, AttributeError):
        raise bad from None
    return info


def _bearer(info) -> str:
    with _lock:
        if _token.get("email") == info["client_email"] and _token.get("until", 0) > time.time() + 60:
            return _token["value"]
    import jwt

    now = int(time.time())
    try:
        assertion = jwt.encode({"iss": info["client_email"], "scope": SCOPE, "aud": TOKEN_URL,
                                "iat": now, "exp": now + 3600}, info["private_key"], algorithm="RS256")
    except Exception:  # noqa: BLE001 — сообщение jwt/cryptography может содержать фрагмент ключа
        raise FetchError("drive_misconfigured", "ключ сервисного аккаунта Drive не подходит для подписи") from None
    body = urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion}).encode()
    try:
        got = fetch.request(TOKEN_URL, method="POST", body=body, follow=False, hosts=API_HOSTS,
                            headers={"Content-Type": "application/x-www-form-urlencoded"})
    except FetchError as exc:
        if exc.code in ("unauthorized", "forbidden", "http_error", "not_found"):
            raise FetchError("drive_misconfigured", "Google отклонил ключ сервисного аккаунта") from None
        raise
    try:
        data = json.loads(got.data)
        value, ttl = data["access_token"], int(data.get("expires_in", 3600))
    except (ValueError, KeyError, TypeError):
        raise FetchError("drive_misconfigured", "Google вернул неожиданный ответ на запрос токена") from None
    with _lock:
        _token.update(email=info["client_email"], value=value, until=time.time() + ttl)
    return value


def _api(info, path: str, key: str, file_id: str):
    headers = {"Authorization": "Bearer " + _bearer(info)}
    if key:
        headers["X-Goog-Drive-Resource-Keys"] = f"{file_id}/{key}"
    try:
        return fetch.request(API + path, headers=headers, follow=False, hosts=API_HOSTS)
    except FetchError as exc:
        if exc.code in ("unauthorized", "forbidden", "not_found"):
            raise access_error(info["client_email"]) from None
        raise


def download(url: str = "", file_id: str = "", filename: str = "") -> fetch.Fetched:
    fid, key = locate(url, file_id)
    info = _credentials()
    if info is None:
        query = {"id": fid, "export": "download", "confirm": "t"}
        if key:
            query["resourcekey"] = key
        try:
            got = fetch.download(PUBLIC + "?" + urlencode(query), filename,
                                 html_hint="Файл Drive не открыт по ссылке.")
        except FetchError as exc:
            if exc.code in ("html_instead_of_file", "unauthorized", "forbidden", "not_found"):
                raise access_error() from None
            raise
        got.host = "Google Drive"
        return got
    fields = "name,mimeType,size,sha256Checksum,trashed,capabilities/canDownload"
    meta_raw = _api(info, quote(fid) + "?" + urlencode({"fields": fields, "supportsAllDrives": "true"}), key, fid)
    try:
        meta = json.loads(meta_raw.data)
    except ValueError:
        raise FetchError("bad_response", "Google Drive вернул неожиданные метаданные") from None
    if str(meta.get("mimeType", "")).startswith("application/vnd.google-apps."):
        raise native_error()
    if meta.get("trashed"):
        raise FetchError("not_found", "Google Drive: файл в корзине")
    if not (meta.get("capabilities") or {}).get("canDownload", True):
        raise access_error(info["client_email"])
    if int(meta.get("size") or 0) > MAX_FILE:
        raise FetchError("too_large", "Google Drive: файл больше 5 МиБ")
    got = _api(info, quote(fid) + "?" + urlencode({"alt": "media", "supportsAllDrives": "true"}), key, fid)
    expected = str(meta.get("sha256Checksum") or "").lower()
    if expected and hashlib.sha256(got.data).hexdigest() != expected:
        raise FetchError("drive_checksum_mismatch", "Google Drive: SHA-256 скачанного файла не совпал с метаданными")
    if not got.data:
        raise FetchError("empty_file", "Google Drive: файл пустой")
    got.host = "Google Drive"
    if fetch.looks_html(got.data, got.mime):
        raise FetchError("html_instead_of_file", "Google Drive вернул веб-страницу вместо файла")
    got.mime = got.mime if got.mime in fetch._MIMES else str(meta.get("mimeType") or "")
    got.headers.pop("content-disposition", None)  # имя берём из метаданных Drive
    got.filename = fetch.name_for(got, "/" + quote(str(meta.get("name") or "")), filename)
    fetch.verify_signature(got.data, got.filename, got.host)
    return got


def remote(source_url: str = "", file_id: str = "", filename: str = "") -> fetch.Fetched:
    """Единая точка для page_import и page_attachment: Drive или обычная HTTPS-ссылка."""
    if file_id or is_drive(source_url):
        return download(source_url, file_id, filename)
    return fetch.download(source_url, filename)


_URL = re.compile(r"https?://[^\s<>\"']+", re.I)


def scrub(change, source_url: str = "", file_id: str = ""):
    """Change для истории без query, подписей и токенов ссылки. Пустой locator — хост или Google Drive."""
    if not (source_url or file_id) or not isinstance(change, dict):
        return change
    host = fetch.host_of(source_url)

    def cut(m):
        url = m.group()
        try:
            parts = urlsplit(url)
            risky = parts.query or parts.fragment or "@" in parts.netloc or parts.hostname == host
        except ValueError:
            risky = True
        return fetch.short(url) if risky else url

    out = {}
    for k, v in change.items():
        if isinstance(v, str):
            if source_url:
                v = v.replace(source_url, fetch.short(source_url))
            v = _URL.sub(cut, v)
        out[k] = v
    if not str(out.get("locator") or "").strip():
        out["locator"] = "Google Drive" if file_id or is_drive(source_url) else (
            f"https://{host}" if host else "внешняя ссылка")
    return out
