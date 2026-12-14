"""Import native Pages from bytes supplied by a client or a visible Plane attachment."""
import hashlib
from html import escape
from html.parser import HTMLParser
from pathlib import Path
import subprocess
import sys

from . import files, pages
from .documents import MAX_TEXT, uid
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
            raise ValueError("PDF extraction failed or exceeded its limit. Use plane-import --transcript.") from exc
        return result.stdout.decode("utf-8")
    return extract(data, suffix)


def import_page(http, project_id, change, filename="", data_base64="", title="", key="",
                source_page_id="", attachment_id="", sha256="", transcript=""):
    pid = uid(project_id)
    if not change.get("reason", "").strip():
        raise ValueError("change.reason required")
    if source_page_id or attachment_id:
        if filename or data_base64 or not (source_page_id and attachment_id):
            raise ValueError("Provide one file or one source_page_id and attachment_id")
        source = pages.attachment(http, "read", pid, source_page_id, attachment_id)
        if not source.get("verified"):
            return source
        filename, data_base64 = source["filename"], source["data_base64"]
        if not sha256:
            sha256 = source["sha256"]
    data, _ = files.decode(filename, "", data_base64)
    digest = hashlib.sha256(data).hexdigest()
    if sha256 and sha256.lower() != digest:
        return {"status": "checksum_mismatch", "verified": False, "written": False}
    text = transcript or extract_file(data, filename)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip() or len(text) > MAX_TEXT or "\x00" in text:
        raise ValueError("Supply UTF-8 TXT, MD, CSV or a text PDF. Check extracted text size and NULs.")
    html = "<pre><code>" + escape(text, quote=False) + "</code></pre>"
    if len(html) > 400000:
        raise ValueError("Escaped page exceeds 400000 characters. Split the source before import.")
    name = (title or filename).strip()
    external_id = "source/" + (key or digest)
    matches = [p for p in pages.inventory(http, pid)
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
    current = pages.dispatch(http, dict(action="retrieve", project_id=pid, page_id=page_id))
    if current.get("status") != "ok" or current.get("history_warning"):
        return {"status": "incomplete", "verified": False, "source": ref}
    body = PageText(current["description_html"])
    files_on_page = current.get("attachments", [])
    if (current.get("access") != 0 or current["name"] != name or current.get("external_id") != external_id
            or current.get("external_source") != SOURCE or "".join(body.parts) != text
            or any(link not in {f["url"] for f in files_on_page} for link in body.links)
            or any(f.get("sha256") != digest for f in files_on_page)):
        return {"status": "conflict", "verified": False, "source": ref,
                "reason": "Existing page or original differs. Inspect the source before retrying."}
    result = pages.attachment(http, "upload", pid, page_id, filename=filename, data_base64=data_base64,
                              expected_version=current["version"], change=change)
    if not result.get("verified") or result.get("history_warning"):
        # The page may already exist even when the attachment was never dispatched.
        failure = {**result, "verified": False, "source": ref}
        if target.get("status") == "created":
            failure.update(written=True, page_created=True)
        return failure
    if result.get("attachment", {}).get("sha256") != digest:
        return {"status": "checksum_mismatch", "verified": False, "source": ref}
    return {**result, "source": ref, "file_sha256": digest,
            "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}
