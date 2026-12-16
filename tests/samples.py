"""Тестовые образцы: локальный TLS-сервер, фейковый мост Pages, маленькие PDF."""
import base64
import datetime
import hashlib
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

_pause = threading.Event().wait  # conftest подменяет time.sleep
NAMES = ["files.test", "other.test", "internal.test", "www.googleapis.com", "oauth2.googleapis.com",
         "drive.usercontent.google.com", "drive.google.com"]


def tiny_pdf(text=None):
    """Одностраничный PDF: с текстовым слоем или «скан» без текста."""
    content = (f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET" if text else "0 0 m 100 100 l S").encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % x for x in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return out


def transcript(size=223 * 1024):
    """Синтетическая русская расшифровка с Markdown, кавычками, & < >, CRLF и BOM."""
    line = ("**Спикер 1** [00:01:02]: «Цитата» — \"кавычки\" & знаки < > `код` ёЁ; решение № 7\r\n"
            "- пункт списка: R&D <tag> & ещё\r\n")
    body = "﻿# Встреча 2026-12-16\r\n\r\n"
    n = 0
    while len(body.encode()) < size:
        n += 1
        body += f"## Блок {n}\r\n" + line * 3
    return body


def make_cert(tmp):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "plane-mcp test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in NAMES]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True,
                                         content_commitment=False, key_encipherment=False,
                                         data_encipherment=False, key_agreement=False, encipher_only=False,
                                         decipher_only=False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(ski, critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ski), critical=False)
            .sign(key, hashes.SHA256()))
    cert_path, key_path = tmp / "cert.pem", tmp / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return cert_path, key_path


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.route()

    def do_POST(self):
        self.route()

    def route(self):
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)) if self.command == "POST" else b""
        self.server.seen.append(dict(host=host, path=self.path, method=self.command, body=body,
                                     headers={k.lower(): v for k, v in self.headers.items()}))
        fn = self.server.routes.get((host, self.path.split("?")[0]))
        if fn is None:
            return reply(self, 404, b"missing")
        fn(self)

    def log_message(self, *args):
        pass


def reply(h, status=200, body=b"", headers=None, length=True):
    h.send_response_only(status)
    for k, v in (headers or {}).items():
        h.send_header(k, v)
    if length:
        h.send_header("Content-Length", str(len(body)))
    h.send_header("Connection", "close")
    h.end_headers()
    h.wfile.write(body)
    h.wfile.flush()
    h.close_connection = True


def drip(h, head=False):
    try:
        if head:
            h.wfile.write(b"HTTP/1.1 200 OK\r\n")
            for _ in range(40):
                h.wfile.write(b"X")
                h.wfile.flush()
                _pause(0.1)
            return
        h.send_response_only(200)
        h.send_header("Content-Length", "100")
        h.end_headers()
        for _ in range(100):
            h.wfile.write(b"a")
            h.wfile.flush()
            _pause(0.1)
    except OSError:
        pass
    h.close_connection = True


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


def start_server(cert, key):
    srv = Server(("127.0.0.1", 0), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    srv.routes, srv.seen = {}, []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class Bridge:
    """Фейковый мост Pages: create / retrieve / inventory / attach / read_file как у backend.py."""

    def __init__(self, pid):
        self.pid, self.pages, self.blobs, self.calls = pid, {}, {}, []
        self.tick = 0
        self.fail_attach = None

    def version(self, p):
        return hashlib.sha256((p["name"] + "\0" + p["description_html"] + "\0" + p["updated_at"]).encode()).hexdigest()

    def stamp(self):
        self.tick += 1
        return f"2026-12-16T00:00:{self.tick:02d}+00:00"

    def snap(self, p):
        return dict(id=p["id"], name=p["name"], access=p["access"], external_source=p["external_source"],
                    external_id=p["external_id"], updated_at=p["updated_at"], description_html=p["description_html"],
                    version=self.version(p), attachments=list(p["files"]), parent_id=None)

    def __call__(self, payload):
        a = payload["args"]
        self.calls.append(a["action"])
        out = self.serve(a)
        return {**out, "project_id": a["project_id"]}

    def serve(self, a):
        act = a["action"]
        if a["project_id"] != self.pid:
            return {"status": "not_found_or_denied"}
        if act == "inventory":
            return dict(status="ok", next_page_results=False, next_cursor=None,
                        results=[{k: v for k, v in self.snap(p).items() if k != "description_html"}
                                 for p in self.pages.values()])
        if act == "create":
            same = [p for p in self.pages.values() if (p["external_source"], p["external_id"]) ==
                    (a["external_source"], a["external_id"])]
            if same:
                p = same[0]
                if p["name"] != a["name"] or p["description_html"].split("<p><a")[0] != a["description_html"]:
                    return {"status": "conflict", "written": False}
                return dict(status="unchanged", verified=True, **self.snap(p))
            p = dict(id=str(uuid4()), name=a["name"], access=a.get("access", 0), files=[],
                     external_source=a["external_source"], external_id=a["external_id"],
                     description_html=a["description_html"], updated_at=self.stamp())
            self.pages[p["id"]] = p
            return dict(status="created", verified=True, **self.snap(p))
        p = self.pages.get(a.get("page_id"))
        if not p:
            return {"status": "not_found_or_denied"}
        if act == "retrieve":
            return dict(status="ok", **self.snap(p))
        if act == "read_file":
            f = next(f for f in p["files"] if f["attachment_id"] == a["attachment_id"])
            return dict(status="ok", verified=True, **f, data_base64=base64.b64encode(self.blobs[f["attachment_id"]]).decode())
        if act == "attach":
            if self.fail_attach:
                return dict(self.fail_attach)
            if p["access"] != 0:
                return {"status": "private_page", "written": False}
            data = base64.b64decode(a["data_base64"])
            digest = hashlib.sha256(data).hexdigest()
            old = next((f for f in p["files"] if f["sha256"] == digest), None)
            if old:
                return dict(status="unchanged", verified=True, **self.snap(p), attachment=old)
            if self.version(p) != a["expected_version"]:
                return {"status": "conflict", "written": False, "version": self.version(p)}
            aid = str(uuid4())
            f = dict(attachment_id=aid, filename=a["filename"], size=len(data), sha256=digest,
                     url=f"https://plane.test/api/assets/{aid}/")
            self.blobs[aid] = data
            p["files"].append(f)
            p["description_html"] += f'<p><a href="{f["url"]}">{a["filename"]}</a></p>'
            p["updated_at"] = self.stamp()
            return dict(status="uploaded", verified=True, **self.snap(p), attachment=f)
        return {"status": "not_found_or_denied"}
