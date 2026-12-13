"""Локальный клиент. Передаёт один явно выбранный файл, включая файлы Google Drive для ПК."""
import argparse
import os
import sys
import asyncio
import base64
import hashlib
import io
from html import escape
import json
from pathlib import Path

from fastmcp import Client

from plane_project_os.documents import MAX_TEXT, uid
from plane_project_os.files import MAX_FILE, decode



def extract(data, suffix):
    if suffix in (".txt", ".md", ".csv"):
        return data.decode("utf-8-sig")
    if suffix == ".pdf":
        from pypdf import PdfReader

        pdf = PdfReader(io.BytesIO(data))
        pages = []
        for n, page in enumerate(pdf.pages, start=1):
            text = (page.extract_text() or "").strip()
            if text:
                pages.append(f"Страница {n}\n{text}")
        return "\n\n".join(pages)
    return ""


def prepare(path: Path, project_id, title="", key="", transcript=None, item_id=""):
    pid = uid(project_id)
    with path.open("rb") as stream:
        data = stream.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise ValueError("файл больше 5 МиБ")
    encoded = base64.b64encode(data).decode("ascii")
    decode(path.name, "", encoded)
    file_args = dict(project_id=pid, filename=path.name, data_base64=encoded)
    if item_id:
        if title or key or transcript:
            raise ValueError("для простого вложения не указывайте title, key или transcript")
        return None, dict(file_args, workitem_id=uid(item_id))
    text = transcript.read_text(encoding="utf-8-sig") if transcript else extract(data, path.suffix.lower())
    if not text.strip():
        raise ValueError("текст не извлечён. Укажите --transcript с расшифровкой или --item для вложения")
    if len(text) > MAX_TEXT or "\x00" in text:
        raise ValueError("текст больше 400000 символов или содержит NUL. Укажите --transcript с подготовленным текстом")
    source = dict(project_id=pid, key="source/" + (key or hashlib.sha256(data).hexdigest()),
                  title=title or path.name, text=text)
    return source, file_args


async def send(client, source, file_args):
    result = {}
    if source:
        doc = (await client.call_tool("document_save", source)).structured_content
        result["source"] = doc
        if not doc or not doc.get("verified") or doc.get("status") not in ("created", "unchanged"):
            return result
        file_args = dict(file_args, workitem_id=doc["id"])
    result["attachment"] = (await client.call_tool("document_attach", file_args)).structured_content
    return result


async def send_page(client, source, file_args, page_id=""):
    """Import into native Pages. Reuse the stable key and verify bytes on retry."""
    change = {"reason": "Импорт исходного файла", "agent": "plane-import", "locator": file_args["filename"]}
    pid = file_args["project_id"]
    result = {}
    if source:
        cursor, seen = "", set()
        while True:
            args = dict(action="list", project_id=pid, per_page=100)
            if cursor:
                args["cursor"] = cursor
            listing = (await client.call_tool("page", args)).structured_content
            if not listing or listing.get("status") != "ok":
                raise ValueError("не удалось проверить список Pages")
            for row in listing["results"]:
                if row.get("external_source") == "project-os-pages" and row.get("external_id") == source["key"]:
                    if page_id:
                        raise ValueError("неоднозначный ключ страницы")
                    page_id = row["id"]
                elif row["name"].casefold() == source["title"].casefold():
                    raise ValueError("страница с таким заголовком уже существует под другим ключом")
            if not listing.get("next_page_results"):
                break
            cursor = listing.get("next_cursor")
            if not cursor or cursor in seen:
                raise ValueError("неполный список Pages")
            seen.add(cursor)
        if not page_id:
            html = "<p>" + escape(source["text"]).replace("\r\n", "\n").replace("\n", "<br>") + "</p>"
            new = (await client.call_tool("page", dict(action="create", project_id=pid, external_id=source["key"],
                    external_source="project-os-pages", name=source["title"], description_html=html,
                    change=change))).structured_content
            if not new or not new.get("verified") or new.get("history_warning"):
                return {"source": new}
            page_id = new["id"]
    current = (await client.call_tool("page", dict(project_id=pid, action="retrieve",
                                                    page_id=uid(page_id)))).structured_content
    if not current or current.get("status") != "ok" or current.get("history_warning"):
        return {"status": "incomplete"}
    if source:
        expected = " ".join(source["text"].split())
        actual = " ".join(current["text"].split())
        if (current["name"] != source["title"] or current["external_id"] != source["key"] or
                (expected != actual and not (current.get("attachments") and actual.startswith(expected + " ")))):
            return {"status": "conflict", "url": current["url"]}
    result["source"] = {k: current[k] for k in ("id", "name", "url", "version")}
    result["attachment"] = (await client.call_tool("page_attachment", dict(file_args, action="upload",
               page_id=page_id, expected_version=current["version"], change=change))).structured_content
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project_id", help="UUID проекта")
    parser.add_argument("file", type=Path)
    parser.add_argument("--title", default="", help="дата и тема источника")
    parser.add_argument("--key", default="", help="стабильный ID источника, по умолчанию SHA-256 файла")
    parser.add_argument("--transcript", type=Path, help="готовая расшифровка UTF-8, например после OCR")
    parser.add_argument("--item", default="", help="UUID готовой карточки, только вложить файл")
    parser.add_argument("--page", default="", help="UUID существующей страницы в Pages")
    parser.add_argument("--mcp-url", default=os.environ.get("PROJECT_OS_MCP_URL"),
                        help="optional remote MCP endpoint (OAuth). Defaults to the local stdio server")
    parser.add_argument("--send", action="store_true", help="загрузить в Plane. Без флага только локальная проверка")
    args = parser.parse_args()
    if args.page and args.item:
        parser.error("выберите --item или --page")
    source, file_args = prepare(args.file, args.project_id, args.title, args.key, args.transcript, args.item or args.page)
    if args.page:
        file_args.pop("workitem_id")
    if not args.send:
        print(json.dumps({"project": args.project_id, "file": args.file.name, "sent": False, "item": args.item,
                          "key": (source or {}).get("key"), "chars": len((source or {}).get("text", ""))},
                         ensure_ascii=False))
        return

    async def upload():
        from fastmcp.client.transports import StdioTransport

        transport = args.mcp_url or StdioTransport(
            command=sys.executable, args=["-m", "plane_project_os"], env=os.environ.copy()
        )
        async with Client(transport, auth="oauth" if args.mcp_url else None) as client:
            if args.item:
                return await send(client, source, file_args)
            return await send_page(client, source, file_args, args.page)

    result = asyncio.run(upload())
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not (result.get("attachment") or {}).get("verified"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
