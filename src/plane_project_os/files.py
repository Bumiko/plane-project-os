"""Приём файла от клиента. Никакого доступа к путям файловой системы сервера."""
import base64
import hashlib
import re
from urllib.parse import urlsplit

import requests

from plane_project_os import state
from plane_project_os.documents import get_item, uid
from plane_project_os.http import OutcomeUnknown, PlaneHTTPError, RateLimited
from plane_project_os.upsert import item_lock_name

MAX_FILE = 5 * 1024 * 1024
TYPES = {"pdf": "application/pdf", "txt": "text/plain", "md": "text/markdown", "csv": "text/csv",
         "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
         "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
         "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}
FILE_SOURCE = "project-os-sha256"


def decode(filename, text, data_base64):
    mime = TYPES.get(filename.rpartition(".")[2].lower())
    if not mime or len(filename.encode()) > 200 or re.search(r'[/\\:\x00-\x1f"]', filename):
        raise ValueError("нужно имя без пути, расширение " + ", ".join(TYPES))
    if bool(text) == bool(data_base64) or (text and not mime.startswith("text/")):
        raise ValueError("укажите либо text для текста, либо data_base64 для файла")
    if len(data_base64) > 4 * ((MAX_FILE + 2) // 3) or len(text) > MAX_FILE:
        raise ValueError("лимит файла 5 МиБ")
    data = text.encode() if text else base64.b64decode(data_base64, validate=True)
    if not 0 < len(data) <= MAX_FILE:
        raise ValueError("нужен непустой файл до 5 МиБ")
    if mime == "application/pdf" and b"%PDF-" not in data[:1024]:
        raise ValueError("отсутствует заголовок PDF")
    return data, mime


def attach(http, project_id, workitem_id, filename, text="", data_base64=""):
    pid, iid = uid(project_id), uid(workitem_id)
    data, mime = decode(filename, text, data_base64)
    digest = hashlib.sha256(data).hexdigest()
    path = f"/projects/{pid}/work-items/{iid}/attachments/"

    def find():
        rows = http.ok(http.get(path), "GET", path)
        if not isinstance(rows, list):
            raise ValueError("неожиданный список вложений")
        return next((r for r in rows if r.get("external_source") == FILE_SOURCE
                     and r.get("external_id") == digest), None)

    with state.locked(item_lock_name(iid)):
        if wait := state.item_uncertain(iid):
            return {"status": "busy", "retry_after": wait}
        get_item(http, pid, iid)
        if previous := find():
            return {"status": "unchanged", "verified": True, "attachment_id": previous["id"],
                    "filename": previous["attributes"]["name"], "sha256": digest}
        payload = {"name": filename, "type": mime, "size": len(data),
                   "external_source": FILE_SOURCE, "external_id": digest}
        resp = http.request("POST", path, json=payload, write=True)
        if resp.status == 409:
            return {"status": "conflict", "reason": "файл уже зарегистрирован, проверьте завершение загрузки",
                    "attachment_id": resp.body.get("id")}
        raw = http.ok(resp, "POST", path, 200, 201)
        aid = uid(raw["asset_id"])
        result = {"attachment_id": aid, "sha256": digest, "filename": filename, "verified": False}
        upload = raw["upload_data"]
        url = upload["url"]
        # URL выдаёт только Plane. Не передаём авторизацию Plane хранилищу.
        if urlsplit(url).scheme != "https" or int(raw["attachment"]["attributes"]["size"]) < len(data):
            return {**result, "status": "incomplete", "reason": "проверьте HTTPS и лимит размера в Plane"}
        try:
            r = requests.post(url, data=upload["fields"], files={"file": (filename, data, mime)},
                              allow_redirects=False, timeout=60)
            if r.status_code not in (200, 201, 204):
                return {**result, "status": "incomplete", "http_status": r.status_code}
            confirm = path + aid + "/"
            patch = http.request("PATCH", confirm, json={"is_uploaded": True}, write=True)
            http.ok(patch, "PATCH", confirm, 200, 204)
        except (OSError, PlaneHTTPError, RateLimited, OutcomeUnknown):
            return {**result, "status": "outcome_unknown", "reason": "проверьте список вложений"}
        try:
            row = find()
        except (OSError, PlaneHTTPError, RateLimited, ValueError):
            row = None
        ok = bool(row and row["id"] == aid and int(row["attributes"]["size"]) == len(data))
        return {**result, "status": "uploaded" if ok else "uploaded_unverified", "verified": ok}
