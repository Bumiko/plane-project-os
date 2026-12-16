"""Import native Pages from bytes supplied by a client or a visible Plane attachment."""
import base64
import hashlib
import re
from html import escape
from html.parser import HTMLParser
from pathlib import Path
import subprocess
import sys

from . import drive, files, history, pages
from .documents import MAX_TEXT, uid
from .fetch import FetchError
from .import_file import extract

SOURCE = "project-os-pages"


class PageText(HTMLParser):
    """Preserve source whitespace, including leading and trailing line breaks."""
    def __init__(self, html):
        super().__init__()
        self.parts = []
        self.links = []
        self.in_link = False
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.links.append(dict(attrs).get("href"))
            self.in_link = True
        elif tag == "br":
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "a":
            self.in_link = False

    def handle_data(self, data):
        if not self.in_link:
            self.parts.append(data)


def extract_file(data, filename):
    suffix = Path(filename).suffix.lower()
    if suffix == ".pdf":
        # Bound untrusted PDF work outside the MCP process.
        try:
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-m", __package__ + ".pdf_text"],
                input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=18, check=True,
            )
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
            raise ValueError("PDF extraction failed or exceeded its limit. Remote agent: pass transcript=<text> to page_import, "
                             "or attach the PDF with page_attachment(upload). Local: plane-import --transcript.") from exc
        return result.stdout.decode("utf-8")
    return extract(data, suffix)


SOURCES = "одно из: data_base64, text, source_url, drive_file_id или source_page_id + attachment_id"
NEXT_PARTIAL = ("Страница уже создана, файл не приложен. Проверьте source.url и повторите тот же вызов "
                "с тем же key после retry_after; не создавайте новый key.")


NEXT_CREATED_CONFLICT = ("Страница создана этим вызовом, но после сохранения редактором текст или название "
                         "разошлись с переданными; файл не приложен. Откройте source.url и сверьте страницу, "
                         "не повторяйте вызов с новым key.")


def summary(name, url, filename, size, digest, verified):
    """Короткий итог: sha256 только подтверждённый адаптером."""
    return {"title": name, "page_url": url, "filename": filename, "size": size, "sha256": digest,
            "verified": bool(verified)}


def check_sources(*given):
    if sum(bool(x) for x in given) != 1:
        raise ValueError("Укажите ровно один источник: " + SOURCES)


def checksum(value):
    if value and not re.fullmatch(r"[0-9a-fA-F]{64}", value):
        raise ValueError("sha256: 64 шестнадцатеричных символа")


def import_page(http, project_id, change, filename="", data_base64="", title="", key="",
                source_page_id="", attachment_id="", sha256="", transcript="", text="", source_url="",
                drive_file_id=""):
    pid = uid(project_id)
    if not isinstance(change, dict) or not str(change.get("reason") or "").strip():
        raise ValueError("change.reason required")
    check_sources(data_base64, text, source_url, drive_file_id, source_page_id or attachment_id)
    checksum(sha256)
    if key and (len(key) > 240 or "\x00" in key or not key.strip()):
        raise ValueError("key: 1..240 символов без NUL")
    if text and Path(filename).suffix.lower() not in (".txt", ".md", ".csv"):
        raise ValueError("text требует filename с расширением .txt, .md или .csv")
    change = drive.scrub(change, source_url, drive_file_id)
    history.metadata(change)
    known = None
    if source_url or drive_file_id:
        known = pages.inventory(http, pid)  # доступ к проекту до скачивания
        try:
            got = drive.remote(source_url, drive_file_id, filename)
        except FetchError as exc:
            return exc.payload()
        filename, data_base64 = got.filename, base64.b64encode(got.data).decode("ascii")
    elif source_page_id or attachment_id:
        if filename or not (source_page_id and attachment_id):
            raise ValueError("Provide one file or one source_page_id and attachment_id")
        source = pages.attachment(http, "read", pid, source_page_id, attachment_id)
        if not source.get("verified"):
            return source
        filename, data_base64 = source["filename"], source["data_base64"]
        if not sha256:
            sha256 = source["sha256"]
    data, _ = files.decode(filename, text, "" if text else data_base64)
    if text:
        data_base64 = base64.b64encode(data).decode("ascii")
    digest = hashlib.sha256(data).hexdigest()
    hash_of = "received_text" if text else "original_file"
    if sha256 and sha256.lower() != digest:
        return {"status": "checksum_mismatch", "verified": False, "written": False, "hash_of": hash_of,
                "expected_sha256": sha256.lower(), "actual_sha256": digest}
    try:
        text = transcript or extract_file(data, filename)
    except UnicodeDecodeError:
        raise ValueError("Файл не в кодировке UTF-8. Сохраните его как UTF-8 (TXT, MD, CSV) "
                         "или приложите через page_attachment.") from None
    if Path(filename).suffix.lower() == ".pdf" and not text.strip():
        return {"status": "no_text_layer", "written": False, "verified": False, "filename": filename,
                "file_sha256": digest, "reason": "В PDF нет текстового слоя (скан).",
                "next": "Повторите тот же вызов с transcript=<готовая расшифровка>: страница получит текст "
                        "и скан. Или приложите PDF к странице через page_attachment."}
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip() or len(text) > MAX_TEXT or "\x00" in text:
        raise ValueError("Supply UTF-8 TXT, MD, CSV or a text PDF. Check extracted text size and NULs.")
    html = "<pre><code>" + escape(text, quote=False) + "</code></pre>"
    if len(html) > 400000:
        raise ValueError("Escaped page exceeds 400000 characters. Split the source before import.")
    name = (title or filename).strip()
    external_id = "source/" + (key or digest)
    matches = [p for p in (known if known is not None else pages.inventory(http, pid))
               if p.get("external_source") == SOURCE and p.get("external_id") == external_id]
    if len(matches) > 1:
        return {"status": "ambiguous", "written": False}
    if matches:
        target = matches[0]
    else:
        target = pages.dispatch(http, dict(action="create", project_id=pid, name=name, description_html=html,
                                           external_source=SOURCE, external_id=external_id, change=change))
        if not target.get("verified") or target.get("history_warning"):
            return target
    page_id = target["id"]
    ref = {"id": page_id, "url": target["url"], "external_id": external_id}
    created = target.get("status") == "created"
    current = pages.dispatch(http, dict(action="retrieve", project_id=pid, page_id=page_id))
    if current.get("status") != "ok" or current.get("history_warning"):
        out = {"status": "incomplete", "verified": False, "source": ref,
               "summary": summary(name, ref["url"], filename, len(data), None, False)}
        if created:
            out.update(written=True, page_created=True, next=NEXT_PARTIAL)
        return out
    body = PageText(current["description_html"])
    files_on_page = current.get("attachments", [])
    if (current.get("access") != 0 or current["name"] != name or current.get("external_id") != external_id
            or current.get("external_source") != SOURCE or "".join(body.parts) != text
            or any(link not in {f["url"] for f in files_on_page} for link in body.links)
            or (files_on_page and digest not in {f.get("sha256") for f in files_on_page})):
        # Другие файлы рядом с оригиналом допустимы (скан, приложенный позже); без оригинала — конфликт.
        existing = [f.get("sha256") for f in files_on_page]
        out = {"status": "conflict", "verified": False, "written": False, "source": ref,
               "existing_sha256": existing[0] if len(existing) == 1 else existing, "new_sha256": digest,
               "reason": "Existing page or original differs. Inspect the source before retrying.",
               "next": "Если это новая редакция, осознанно создайте новую страницу: новый key и в change "
                       "или тексте ссылка на прежнюю страницу (source.url). Прежнюю не перезаписывайте."}
        if created:
            out.update(written=True, page_created=True, next=NEXT_CREATED_CONFLICT)
        return out
    result = pages.attachment(http, "upload", pid, page_id, filename=filename, data_base64=data_base64,
                              expected_version=current["version"], change=change)
    attached = result.get("attachment") or {}
    if not result.get("verified") or result.get("history_warning"):
        # The page may already exist even when the attachment was never dispatched.
        failure = {**result, "verified": False, "source": ref, "hash_of": hash_of,
                   "summary": summary(name, ref["url"], filename, len(data), None, False)}
        if created:
            failure.update(written=True, page_created=True, next=NEXT_PARTIAL)
        return failure
    if attached.get("sha256") != digest:
        return {"status": "checksum_mismatch", "verified": False, "source": ref, "hash_of": hash_of,
                "summary": summary(name, ref["url"], filename, len(data), None, False)}
    out = {**result, "source": ref, "file_sha256": digest, "hash_of": hash_of,
           "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
           "summary": summary(name, ref["url"], filename, attached.get("size", len(data)), attached["sha256"], True)}
    if source_url or drive_file_id:
        from .workflow import warnings
        if alerts := warnings(text):
            out["visibility_warnings"] = alerts
    return out
