"""Внешний загрузчик, Google Drive и импорт по ссылке/тексту. Без внешней сети."""
import base64
import hashlib
import json
import logging
import socket
import ssl
import time
from uuid import uuid4

import pytest

from plane_project_os import drive, fetch, page_import, pages
from plane_project_os.fetch import FetchError
from plane_project_os.files import MAX_FILE
from plane_project_os.http import PlaneHTTP
import samples
from samples import Bridge, drip, reply, tiny_pdf

PID = str(uuid4())
HTTP = PlaneHTTP("https://plane.test", "demo", {"X-Api-Key": "plane-secret-key"})
SECRET = "SeCrEtToKeN42"
CHANGE = {"reason": "test import"}


@pytest.fixture(scope="session")
def tls(tmp_path_factory):
    cert, key = samples.make_cert(tmp_path_factory.mktemp("tls"))
    srv = samples.start_server(cert, key)
    yield srv, cert
    srv.shutdown()


@pytest.fixture
def net(tls, monkeypatch):
    """Локальный TLS-сервер: точечно подменены DNS, порт, доверие к сертификату и проверка адреса."""
    srv, cert = tls
    srv.routes.clear()
    srv.seen.clear()
    dns = {name: ["127.0.0.1"] for name in samples.NAMES}
    dns["internal.test"] = ["10.0.0.7"]
    monkeypatch.setattr(fetch, "PORT", srv.server_address[1])
    monkeypatch.setattr(fetch, "context", lambda: ssl.create_default_context(cafile=str(cert)))
    monkeypatch.setattr(fetch, "resolve", lambda host: list(dns.get(host) or _nx(host)))
    monkeypatch.setattr(fetch, "allowed", lambda ip: ip == "127.0.0.1")  # только тестовый сервер
    monkeypatch.delenv("PLANE_MCP_DRIVE_CREDENTIALS", raising=False)
    drive._token.clear()
    srv.dns = dns
    return srv


def _nx(host):
    raise FetchError("dns_failed", f"{host}: имя не найдено")


def code_of(fn, *args, **kwargs):
    with pytest.raises(FetchError) as info:
        fn(*args, **kwargs)
    return info.value


# --- SSRF без подмен ------------------------------------------------------------------------

@pytest.mark.parametrize("ip", ["127.0.0.1", "10.1.2.3", "169.254.169.254", "100.64.0.1", "192.168.1.1",
                                "172.16.0.1", "0.0.0.0", "224.0.0.1", "240.0.0.1", "::1", "::ffff:127.0.0.1",
                                "::ffff:10.0.0.1", "64:ff9b::a9fe:a9fe", "64:ff9b::7f00:1", "2002:7f00:1::",
                                "2001:0:4136:e378:8000:63bf:80ff:fffe", "fe80::1", "fc00::1", "ff02::1"])
def test_internal_addresses_rejected(ip):
    assert not fetch.public(ip)


@pytest.mark.parametrize("ip", ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"])
def test_public_addresses_pass(ip):
    assert fetch.public(ip)


def test_mixed_dns_answer_rejected(monkeypatch):
    monkeypatch.setattr(fetch, "resolve", lambda host: ["8.8.8.8", "10.0.0.1"])
    assert code_of(fetch.checked_address, "mixed.test").code == "blocked_address"
    monkeypatch.setattr(fetch, "resolve", lambda host: ["8.8.8.8", "::ffff:169.254.169.254"])
    assert code_of(fetch.checked_address, "mixed.test").code == "blocked_address"


def test_own_address_rejected(monkeypatch):
    assert fetch.own("127.0.0.1") and not fetch.own("8.8.8.8")
    monkeypatch.setattr(fetch, "public", lambda ip: True)  # даже «публичный» адрес машины запрещён
    assert not fetch.allowed("127.0.0.1")


@pytest.mark.parametrize("url,code", [
    ("http://files.test/a.txt", "insecure_url"), ("https://user:pw@files.test/a.txt", "invalid_url"),
    ("https://files.test:8443/a.txt", "port_not_allowed"), ("https://files.test/a b", "invalid_url"),
    ("ftp://files.test/a", "insecure_url"), ("https:///a", "invalid_url"), ("", "invalid_url"),
    ("https://169.254.169.254/latest/meta-data/", "blocked_address"), ("https://localhost/x.txt", "blocked_address"),
    ("https://[::1]/x.txt", "blocked_address"), ("https://127.0.0.1/x.txt", "blocked_address"),
])
def test_bad_urls_without_network(url, code):
    assert code_of(fetch.download, url).code == code


def test_idn_and_path_encoding():
    target = fetch.parse("https://пример.рф/папка/файл 1.txt#frag".replace(" ", "%20"))
    assert target.host == "xn--e1afmkfd.xn--p1ai" and "#" not in target.url
    assert target.path == "/%D0%BF%D0%B0%D0%BF%D0%BA%D0%B0/%D1%84%D0%B0%D0%B9%D0%BB%201.txt"


# --- загрузка через локальный TLS ------------------------------------------------------------

def test_download_ok_and_no_plane_headers(net, monkeypatch):
    net.routes[("files.test", "/doc.txt")] = lambda h: reply(h, body=b"hello", headers={"Content-Type": "text/plain"})
    calls = []
    real = net.dns["files.test"]
    monkeypatch.setattr(fetch, "resolve", lambda host: calls.append(host) or real)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: pytest.fail("второй DNS-запрос"))
    got = fetch.download(f"https://files.test/doc.txt?token={SECRET}#x")
    assert got.data == b"hello" and got.filename == "doc.txt" and calls == ["files.test"]
    seen = net.seen[-1]
    assert seen["path"] == f"/doc.txt?token={SECRET}"
    assert seen["headers"]["accept-encoding"] == "identity"
    assert not {"x-api-key", "authorization", "cookie", "proxy-authorization"} & set(seen["headers"])


def test_rebinding_second_answer_unused(net, monkeypatch):
    net.routes[("files.test", "/a.txt")] = lambda h: reply(h, body=b"ok")
    answers = iter([["127.0.0.1"], ["10.9.9.9"]])
    monkeypatch.setattr(fetch, "resolve", lambda host: next(answers))
    assert fetch.download("https://files.test/a.txt").data == b"ok"
    assert next(answers) == ["10.9.9.9"]  # второй ответ так и не запрошен


def test_redirects(net):
    net.routes[("files.test", "/r")] = lambda h: reply(h, 302, headers={"Location": "https://other.test/f.md"})
    net.routes[("other.test", "/f.md")] = lambda h: reply(h, body=b"# md")
    got = fetch.download("https://files.test/r")
    assert got.data == b"# md" and got.filename == "f.md"
    net.routes[("files.test", "/in")] = lambda h: reply(h, 302, headers={"Location": "https://internal.test/x"})
    assert code_of(fetch.download, "https://files.test/in").code == "blocked_address"
    assert not [s for s in net.seen if s["host"] == "internal.test"]
    net.routes[("files.test", "/http")] = lambda h: reply(h, 301, headers={"Location": "http://other.test/f.md"})
    assert code_of(fetch.download, "https://files.test/http").code == "insecure_redirect"
    net.routes[("files.test", "/loop")] = lambda h: reply(h, 302, headers={"Location": "/loop2"})
    net.routes[("files.test", "/loop2")] = lambda h: reply(h, 302, headers={"Location": "/loop"})
    assert code_of(fetch.download, "https://files.test/loop").code == "redirect_loop"
    for i in range(7):
        net.routes[("files.test", f"/c{i}")] = (lambda n: lambda h: reply(h, 307, headers={"Location": f"/c{n}"}))(i + 1)
    assert code_of(fetch.download, "https://files.test/c0").code == "too_many_redirects"


def test_size_limits(net):
    net.routes[("files.test", "/big")] = lambda h: reply(h, body=b"", headers={"Content-Length": str(MAX_FILE + 1)},
                                                         length=False)

    def stream(h):
        h.send_response_only(200)
        h.send_header("Connection", "close")
        h.end_headers()
        try:
            for _ in range(6):
                h.wfile.write(b"x" * (1024 * 1024))
        except OSError:
            pass
        h.close_connection = True
    net.routes[("files.test", "/stream.txt")] = stream
    assert code_of(fetch.download, "https://files.test/big").code == "too_large"
    assert code_of(fetch.download, "https://files.test/stream.txt").code == "too_large"


def test_truncated_and_drip(net, monkeypatch):
    def cut(h):
        h.send_response_only(200)
        h.send_header("Content-Length", "1000")
        h.end_headers()
        h.wfile.write(b"x" * 10)
        h.wfile.flush()
        h.close_connection = True
    net.routes[("files.test", "/cut.txt")] = cut
    assert code_of(fetch.download, "https://files.test/cut.txt").code == "truncated"
    monkeypatch.setattr(fetch, "DEADLINE", 1.0)
    net.routes[("files.test", "/drip.txt")] = drip
    net.routes[("files.test", "/head.txt")] = lambda h: drip(h, head=True)
    for path in ("/drip.txt", "/head.txt"):
        started = time.monotonic()
        assert code_of(fetch.download, "https://files.test" + path).code == "timeout"
        assert time.monotonic() - started < 3


@pytest.mark.parametrize("status,code", [(401, "unauthorized"), (403, "forbidden"), (404, "not_found"),
                                         (500, "http_error")])
def test_status_codes(net, status, code):
    net.routes[("files.test", "/s.txt")] = lambda h: reply(h, status, b"no")
    err = code_of(fetch.download, "https://files.test/s.txt")
    assert err.code == code and "files.test" in err.reason


def test_html_compressed_and_signature(net):
    net.routes[("files.test", "/page.pdf")] = lambda h: reply(h, body=b"<html>login</html>",
                                                             headers={"Content-Type": "text/html; charset=utf-8"})
    net.routes[("files.test", "/sneaky.txt")] = lambda h: reply(h, body=b"\n <!DOCTYPE html><p>x",
                                                               headers={"Content-Type": "text/plain"})
    net.routes[("files.test", "/gz.txt")] = lambda h: reply(h, body=b"\x1f\x8b", headers={"Content-Encoding": "gzip"})
    net.routes[("files.test", "/fake.pdf")] = lambda h: reply(h, body=b"not a pdf")
    net.routes[("files.test", "/fake.png")] = lambda h: reply(h, body=b"GIF89a")
    net.routes[("files.test", "/nul.txt")] = lambda h: reply(h, body=b"a\x00b")
    for path, code in [("/page.pdf", "html_instead_of_file"), ("/sneaky.txt", "html_instead_of_file"),
                       ("/gz.txt", "compressed_response"), ("/fake.pdf", "signature_mismatch"),
                       ("/fake.png", "signature_mismatch"), ("/nul.txt", "signature_mismatch")]:
        err = code_of(fetch.download, "https://files.test" + path)
        assert err.code == code, path
    assert "прямая ссылка" in code_of(fetch.download, "https://files.test/page.pdf").reason


def test_filenames(net):
    net.routes[("files.test", "/dl")] = lambda h: reply(h, body=b"%PDF-1.4 x", headers={
        "Content-Disposition": "attachment; filename=\"plain.pdf\"; filename*=UTF-8''%D0%BE%D1%82%D1%87%D1%91%D1%82.pdf"})
    net.routes[("files.test", "/noext")] = lambda h: reply(h, body=b"text", headers={"Content-Type": "text/markdown"})
    net.routes[("files.test", "/x.bin")] = lambda h: reply(h, body=b"text", headers={"Content-Type": "application/x"})
    assert fetch.download("https://files.test/dl").filename == "отчёт.pdf"
    assert fetch.download("https://files.test/dl", "explicit.pdf").filename == "explicit.pdf"
    assert fetch.download("https://files.test/noext").filename == "noext.md"
    assert code_of(fetch.download, "https://files.test/x.bin").code == "filename_required"
    long = fetch.clean_name("я" * 300 + ".txt")
    assert len(long.encode()) <= 200 and long.endswith(".txt")
    assert fetch.clean_name('a/b\\c:"d".txt') == "a_b_c__d_.txt"


def test_busy_when_two_downloads_running():
    assert fetch._SLOTS.acquire(blocking=False) and fetch._SLOTS.acquire(blocking=False)
    try:
        err = code_of(fetch.request, "https://files.test/a.txt")
        assert err.code == "busy" and err.payload()["status"] == "busy" and err.payload()["retry_after"]
    finally:
        fetch._SLOTS.release()
        fetch._SLOTS.release()


def test_no_url_or_secret_in_errors(net, caplog):
    caplog.set_level(logging.DEBUG)
    net.routes[("files.test", "/x.txt")] = lambda h: reply(h, 403, b"denied " + SECRET.encode())
    for url in (f"https://files.test/x.txt?token={SECRET}", f"https://files.test/missing?sig={SECRET}",
                f"http://files.test/?a={SECRET}", f"https://internal.test/?k={SECRET}"):
        err = code_of(fetch.download, url)
        text = json.dumps(err.payload(), ensure_ascii=False) + str(err) + repr(err.args)
        assert SECRET not in text and "?" not in err.reason
        assert err.__cause__ is None and err.__context__ is None or SECRET not in str(err.__context__)
    assert SECRET not in caplog.text


# --- Google Drive ---------------------------------------------------------------------------

def test_drive_links():
    fid = "1AbCdEfGhIjKlMnOp"
    for url in (f"https://drive.google.com/file/d/{fid}/view?usp=sharing", f"https://drive.google.com/open?id={fid}",
                f"https://drive.google.com/uc?id={fid}&export=download"):
        assert drive.locate(url) == (fid, "")
    assert drive.locate(f"https://drive.google.com/file/d/{fid}/view?resourcekey=0-abc") == (fid, "0-abc")
    assert code_of(drive.locate, f"https://docs.google.com/document/d/{fid}/edit").code == "drive_native_document"
    assert code_of(drive.locate, "", "bad id!").code == "invalid_drive_id"


def test_drive_public_and_closed(net):
    fid = "1PublicFileId00"
    net.routes[("drive.usercontent.google.com", "/download")] = lambda h: reply(
        h, body=tiny_pdf("Drive"), headers={"Content-Disposition": 'attachment; filename="report.pdf"',
                                            "Content-Type": "application/pdf"})
    got = drive.remote("", fid)
    assert got.filename == "report.pdf" and got.data.startswith(b"%PDF")
    assert f"id={fid}" in net.seen[-1]["path"] and "confirm=t" in net.seen[-1]["path"]
    net.routes[("drive.usercontent.google.com", "/download")] = lambda h: reply(
        h, body=b"<!doctype html><title>Sign in</title>", headers={"Content-Type": "text/html"})
    err = code_of(drive.remote, f"https://drive.google.com/file/d/{fid}/view")
    assert err.code == "drive_access_required" and "Читатель" in err.reason
    net.routes[("drive.usercontent.google.com", "/download")] = lambda h: reply(h, 403, b"no")
    assert code_of(drive.remote, "", fid).code == "drive_access_required"


def _service_account(tmp_path, monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    path = tmp_path / "sa.json"
    path.write_text(json.dumps({"type": "service_account", "client_email": "reader@proj.iam.gserviceaccount.com",
                                "private_key": pem, "token_uri": drive.TOKEN_URL}))
    monkeypatch.setenv("PLANE_MCP_DRIVE_CREDENTIALS", str(path))
    return path


def test_drive_service_account(net, tmp_path, monkeypatch):
    _service_account(tmp_path, monkeypatch)
    fid = "1PrivateFileId0"
    body = b"# private notes\n"
    meta = {"name": "notes.md", "mimeType": "text/markdown", "size": str(len(body)),
            "sha256Checksum": hashlib.sha256(body).hexdigest(), "trashed": False, "capabilities": {"canDownload": True}}
    net.routes[("oauth2.googleapis.com", "/token")] = lambda h: reply(h, body=json.dumps(
        {"access_token": "ya29.TOKEN", "expires_in": 3600}).encode(), headers={"Content-Type": "application/json"})

    def files(h):
        if "alt=media" in h.path:
            return reply(h, body=body, headers={"Content-Type": "text/markdown"})
        reply(h, body=json.dumps(meta).encode(), headers={"Content-Type": "application/json"})
    net.routes[("www.googleapis.com", f"/drive/v3/files/{fid}")] = files
    got = drive.remote(f"https://drive.google.com/file/d/{fid}/view?resourcekey=0-k", "")
    assert got.data == body and got.filename == "notes.md"
    api = [s for s in net.seen if s["host"] == "www.googleapis.com"]
    assert all(s["headers"]["authorization"] == "Bearer ya29.TOKEN" for s in api) and len(api) == 2
    assert api[0]["headers"]["x-goog-drive-resource-keys"] == f"{fid}/0-k" and "supportsAllDrives=true" in api[0]["path"]
    assert sum(s["host"] == "oauth2.googleapis.com" for s in net.seen) == 1
    drive.remote("", fid)
    assert sum(s["host"] == "oauth2.googleapis.com" for s in net.seen) == 1  # токен из кэша
    # неверный sha256Checksum
    meta["sha256Checksum"] = "0" * 64
    assert code_of(drive.remote, "", fid).code == "drive_checksum_mismatch"
    # нативный документ
    meta.update(mimeType="application/vnd.google-apps.document", sha256Checksum="")
    assert code_of(drive.remote, "", fid).code == "drive_native_document"
    # токен не уходит на чужой хост: редирект отклоняется, other.test запроса не получает
    meta.update(mimeType="text/markdown")
    net.routes[("www.googleapis.com", f"/drive/v3/files/{fid}")] = lambda h: (
        reply(h, 302, headers={"Location": "https://other.test/steal"}) if "alt=media" in h.path
        else reply(h, body=json.dumps(meta).encode()))
    assert code_of(drive.remote, "", fid).code == "redirect_refused"
    assert not [s for s in net.seen if s["host"] == "other.test"]
    assert all(s["host"] in drive.API_HOSTS for s in net.seen if "authorization" in s["headers"])
    # закрытый для сервисного аккаунта файл
    net.routes[("www.googleapis.com", f"/drive/v3/files/{fid}")] = lambda h: reply(h, 404, b"{}")
    err = code_of(drive.remote, "", fid)
    assert err.code == "drive_access_required" and "reader@proj.iam.gserviceaccount.com" in err.reason


@pytest.mark.parametrize("content", ["not json", json.dumps({"type": "service_account"}),
                                     json.dumps({"type": "service_account", "client_email": "a@b",
                                                 "private_key": "-----BEGIN PRIVATE KEY-----\nSECRETKEY\n"})])
def test_drive_bad_key(net, tmp_path, monkeypatch, content):
    path = tmp_path / "broken-key.json"
    path.write_text(content)
    monkeypatch.setenv("PLANE_MCP_DRIVE_CREDENTIALS", str(path))
    err = code_of(drive.remote, "", "1PrivateFileId0")
    assert err.code == "drive_misconfigured"
    assert "broken-key" not in err.reason and "SECRETKEY" not in err.reason and str(tmp_path) not in err.reason
    assert not [s for s in net.seen if s["host"] == "oauth2.googleapis.com"]


def test_drive_relative_key_path(monkeypatch):
    monkeypatch.setenv("PLANE_MCP_DRIVE_CREDENTIALS", "sa.json")
    assert code_of(drive.remote, "", "1PrivateFileId0").code == "drive_misconfigured"


# --- импорт и вложения через фейковый мост -------------------------------------------------

@pytest.fixture
def bridge(monkeypatch):
    b = Bridge(PID)
    monkeypatch.setattr(pages, "exchange", b)
    return b


def test_text_import_keeps_bytes(bridge):
    text = samples.transcript()
    raw = text.encode("utf-8")
    assert 220 * 1024 < len(raw) < 240 * 1024 and raw.startswith(b"\xef\xbb\xbf") and b"\r\n" in raw
    out = page_import.import_page(HTTP, PID, CHANGE, "meeting.md", title="Встреча", text=text)
    assert out["status"] == "uploaded" and out["verified"] and out["hash_of"] == "received_text"
    assert out["file_sha256"] == hashlib.sha256(raw).hexdigest() == out["summary"]["sha256"]
    page = next(iter(bridge.pages.values()))
    stored = bridge.blobs[page["files"][0]["attachment_id"]]
    assert stored == raw
    normalized = text.lstrip("﻿").replace("\r\n", "\n")
    assert out["text_sha256"] == hashlib.sha256(normalized.encode()).hexdigest()
    assert out["summary"] == {"title": "Встреча", "page_url": out["source"]["url"], "filename": "meeting.md",
                              "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest(), "verified": True}
    again = page_import.import_page(HTTP, PID, CHANGE, "meeting.md", title="Встреча", text=text)
    assert again["status"] == "unchanged" and again["source"]["id"] == out["source"]["id"]
    assert len(bridge.pages) == 1 and len(page["files"]) == 1


def test_text_import_conflict_by_key(bridge):
    first = page_import.import_page(HTTP, PID, CHANGE, "a.txt", title="A", key="k1", text="one")
    other = page_import.import_page(HTTP, PID, CHANGE, "a.txt", title="A", key="k1", text="two")
    assert other["status"] == "conflict" and other["written"] is False
    assert other["source"]["id"] == first["source"]["id"] and other["source"]["url"]
    assert other["existing_sha256"] == hashlib.sha256(b"one").hexdigest()
    assert other["new_sha256"] == hashlib.sha256(b"two").hexdigest() and "key" in other["next"]



def test_extra_file_next_to_original_is_unchanged(bridge):
    first = page_import.import_page(HTTP, PID, CHANGE, "meeting.md", title="M", key="k2", text="Расшифровка")
    page = bridge.pages[first["source"]["id"]]
    scan = pages.attachment(HTTP, "upload", PID, page["id"], filename="scan.pdf",
                            data_base64=base64.b64encode(tiny_pdf()).decode(),
                            expected_version=bridge.version(page), change=CHANGE)
    assert scan["verified"] and len(page["files"]) == 2
    again = page_import.import_page(HTTP, PID, CHANGE, "meeting.md", title="M", key="k2", text="Расшифровка")
    assert again["status"] == "unchanged" and again["verified"] and again["source"]["id"] == page["id"]
    assert len(bridge.pages) == 1 and len(page["files"]) == 2


def test_files_without_original_conflict(bridge):
    first = page_import.import_page(HTTP, PID, CHANGE, "meeting.md", title="M", key="k3", text="Текст")
    page = bridge.pages[first["source"]["id"]]
    page["files"][0]["sha256"] = "0" * 64  # на странице файл, но не наш оригинал
    out = page_import.import_page(HTTP, PID, CHANGE, "meeting.md", title="M", key="k3", text="Текст")
    assert out["status"] == "conflict" and out["written"] is False and "page_created" not in out
    assert out["existing_sha256"] == "0" * 64 and "attach" not in bridge.calls[-2:]


def test_conflict_on_created_page_reports_write(bridge, monkeypatch):
    def normalizing(payload):
        out = bridge(payload)
        if payload["args"]["action"] == "create" and out.get("status") == "created":
            bridge.pages[out["id"]]["description_html"] = "<p>изменено редактором</p>"
        return out
    monkeypatch.setattr(pages, "exchange", normalizing)
    out = page_import.import_page(HTTP, PID, CHANGE, "a.md", title="T", key="k4", text="исходный")
    assert out["status"] == "conflict" and out["written"] is True and out["page_created"] is True
    assert out["verified"] is False and "source.url" in out["next"] and out["source"]["url"]
    assert "attach" not in bridge.calls

@pytest.mark.parametrize("kwargs", [
    dict(text="x", data_base64="eA=="), dict(text="x", source_url="https://files.test/a.txt"),
    dict(source_url="https://files.test/a.txt", drive_file_id="1AbCdEfGhIjKlMnOp"),
    dict(data_base64="eA==", source_page_id=str(uuid4()), attachment_id=str(uuid4())), dict(),
])
def test_sources_are_exclusive(bridge, kwargs):
    with pytest.raises(ValueError, match="ровно один"):
        page_import.import_page(HTTP, PID, CHANGE, "a.txt", **kwargs)
    assert bridge.calls == []


@pytest.mark.parametrize("kwargs", [
    dict(text="x", data_base64="eA=="), dict(text="x", source_url="https://files.test/a.txt"),
    dict(source_url="https://files.test/a.txt", drive_file_id="1AbCdEfGhIjKlMnOp"), dict(),
])
def test_attachment_sources_are_exclusive(bridge, kwargs):
    with pytest.raises(ValueError, match="ровно один"):
        pages.attachment(HTTP, "upload", PID, str(uuid4()), filename="a.txt", expected_version="a" * 64,
                         change=CHANGE, **kwargs)
    assert bridge.calls == []


def test_text_needs_text_filename(bridge):
    for name in ("", "scan.pdf", "x.docx"):
        with pytest.raises(ValueError):
            page_import.import_page(HTTP, PID, CHANGE, name, text="hello")
    assert bridge.calls == []


def test_non_utf8_reason(bridge):
    out_err = None
    try:
        page_import.import_page(HTTP, PID, CHANGE, "cp.txt", base64.b64encode("Привет".encode("cp1251")).decode())
    except ValueError as exc:
        out_err = str(exc)
    assert out_err and "UTF-8" in out_err


def test_scan_without_text_layer(bridge):
    scan = base64.b64encode(tiny_pdf()).decode()
    out = page_import.import_page(HTTP, PID, CHANGE, "scan.pdf", scan)
    assert out["status"] == "no_text_layer" and out["written"] is False and "page_attachment" in out["next"]
    assert "transcript" in out["next"]
    assert "create" not in bridge.calls and "attach" not in bridge.calls
    done = page_import.import_page(HTTP, PID, CHANGE, "scan.pdf", scan, transcript="Расшифровка скана")
    assert done["verified"] and done["hash_of"] == "original_file"
    page = bridge.pages[done["source"]["id"]]
    assert "Расшифровка скана" in page["description_html"] and len(page["files"]) == 1
    assert page["files"][0]["sha256"] == hashlib.sha256(tiny_pdf()).hexdigest() == done["summary"]["sha256"]
    text_pdf = page_import.import_page(HTTP, PID, CHANGE, "t.pdf", base64.b64encode(tiny_pdf("Hello PDF")).decode())
    assert text_pdf["verified"]


def test_partial_write_reports_next_step(bridge):
    bridge.fail_attach = {"status": "busy", "written": False, "retry_after": 8}
    out = page_import.import_page(HTTP, PID, CHANGE, "a.md", title="T", text="# x")
    assert out["written"] and out["page_created"] and not out["verified"] and out["next"]
    assert out["source"]["id"] and out["source"]["url"] and out["summary"]["verified"] is False
    assert out["summary"]["sha256"] is None and out["summary"]["page_url"] == out["source"]["url"]
    bridge.fail_attach = None
    retry = page_import.import_page(HTTP, PID, CHANGE, "a.md", title="T", text="# x")
    assert retry["verified"] and retry["source"]["id"] == out["source"]["id"] and len(bridge.pages) == 1


def test_import_from_url_scrubs_history(net, bridge):
    url = f"https://files.test/notes.md?X-Amz-Signature={SECRET}&token={SECRET}"
    net.routes[("files.test", "/notes.md")] = lambda h: reply(h, body="# Заметки\n".encode(),
                                                             headers={"Content-Type": "text/markdown"})
    change = {"reason": f"импорт {url}", "author": "owner"}
    out = page_import.import_page(HTTP, PID, change, title="Заметки", source_url=url)
    assert out["verified"] and out["summary"]["filename"] == "notes.md"
    from plane_project_os import page_history
    log = page_history.versions(HTTP, PID, out["source"]["id"])
    dumped = json.dumps(log, ensure_ascii=False) + json.dumps(out, ensure_ascii=False)
    assert SECRET not in dumped and "https://files.test/…" in dumped
    assert log["versions"][0]["change"]["locator"] == "https://files.test"


def test_import_url_checks_access_first(net, bridge):
    with pytest.raises(Exception):
        page_import.import_page(HTTP, str(uuid4()), CHANGE, source_url="https://files.test/a.txt")
    assert not net.seen


def test_attachment_from_url(net, bridge):
    page = bridge.serve(dict(action="create", project_id=PID, name="P", description_html="<p>x</p>",
                             external_source="s", external_id="e"))
    version = page["version"]
    pdf = tiny_pdf()
    net.routes[("files.test", "/scan.pdf")] = lambda h: reply(h, body=pdf, headers={"Content-Type": "application/pdf"})
    bad = pages.attachment(HTTP, "upload", PID, page["id"], expected_version=version, change=CHANGE,
                           source_url="https://files.test/scan.pdf", sha256="0" * 64)
    assert bad["status"] == "checksum_mismatch" and bad["written"] is False and "attach" not in bridge.calls
    ok = pages.attachment(HTTP, "upload", PID, page["id"], expected_version=version, change=CHANGE,
                          source_url="https://files.test/scan.pdf", sha256=hashlib.sha256(pdf).hexdigest())
    assert ok["verified"] and ok["summary"]["sha256"] == hashlib.sha256(pdf).hexdigest()
    assert ok["summary"]["filename"] == "scan.pdf" and ok["hash_of"] == "original_file"
    again = pages.attachment(HTTP, "upload", PID, page["id"], expected_version=version, change=CHANGE,
                             source_url="https://files.test/scan.pdf")
    assert again["status"] == "unchanged"
    stale = pages.attachment(HTTP, "upload", PID, page["id"], expected_version=version, change=CHANGE,
                             text="другое", filename="n.txt")
    assert stale["status"] == "conflict"
    bridge.pages[page["id"]]["access"] = 1
    private = pages.attachment(HTTP, "upload", PID, page["id"], expected_version=version, change=CHANGE,
                               source_url="https://files.test/scan.pdf")
    assert private["status"] == "private_page" and len(net.seen) == 3


def test_attachment_text_keeps_bytes(bridge):
    page = bridge.serve(dict(action="create", project_id=PID, name="P", description_html="<p>x</p>",
                             external_source="s", external_id="e"))
    text = samples.transcript()
    out = pages.attachment(HTTP, "upload", PID, page["id"], filename="t.md", text=text,
                           expected_version=page["version"], change=CHANGE)
    assert out["verified"] and out["hash_of"] == "received_text"
    assert bridge.blobs[out["attachment"]["attachment_id"]] == text.encode("utf-8")


def test_old_signatures_still_work(bridge):
    data = b"R&D\r\nA    B"
    out = page_import.import_page(HTTP, PID, CHANGE, "file.txt", base64.b64encode(data).decode(), "T", "", "", "",
                                  hashlib.sha256(data).hexdigest(), "")
    assert out["verified"] and out["hash_of"] == "original_file"
    page = bridge.pages[out["source"]["id"]]
    up = pages.attachment(HTTP, "upload", PID, page["id"], "", "n.txt", "", "note", bridge.version(page), CHANGE)
    assert up["verified"]


def test_tools_through_mcp(mcp, bridge, net, monkeypatch, caplog):
    import asyncio
    from fastmcp import Client
    from plane_project_os import layer

    for m in mcp.middleware:
        if type(m).__name__ == "PlaneLoggingMiddleware":
            m.include_payloads = False  # как в проде: LOG_PAYLOADS=false
    monkeypatch.setattr(layer.PlaneHTTP, "from_context", classmethod(lambda cls: HTTP))
    caplog.set_level(logging.DEBUG)
    url = f"https://files.test/n.txt?token={SECRET}"
    net.routes[("files.test", "/n.txt")] = lambda h: reply(h, 404, b"x")

    async def go():
        async with Client(mcp) as c:
            tools = {t.name: t for t in await c.list_tools()}
            calls = [await c.call_tool("page_import", dict(project_id=PID, change={"reason": "r"},
                                                           source_url=url), raise_on_error=False),
                     await c.call_tool("page_import", dict(project_id=PID, change={"reason": "r"},
                                                           source_url=[url]), raise_on_error=False),
                     await c.call_tool("page_import", dict(project_id=PID, change={"reason": "r", "locator": "minutes"},
                                                           text="a@b.example.org", filename="x.txt"),
                                       raise_on_error=False)]
            return tools, calls

    tools, calls = asyncio.run(go())
    assert len(tools) == 38
    for name in ("page_import", "page_attachment"):
        assert tools[name].annotations.openWorldHint is True
        assert {"source_url", "drive_file_id"} <= tools[name].inputSchema["properties"].keys()
    assert "text" in tools["page_import"].inputSchema["properties"]
    assert "sha256" in tools["page_attachment"].inputSchema["properties"]
    texts = ["".join(getattr(b, "text", "") for b in r.content) for r in calls]
    assert json.loads(texts[0])["code"] == "not_found" and calls[1].is_error
    assert json.loads(texts[2])["verified"] and json.loads(texts[2])["visibility_warnings"] == ["email"]
    assert SECRET not in "".join(texts) and SECRET not in caplog.text
    from plane_project_os import page_history
    pid = json.loads(texts[2])["source"]["id"]
    assert SECRET not in json.dumps(page_history.versions(HTTP, PID, pid), ensure_ascii=False)
