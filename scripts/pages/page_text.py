"""Pure text extraction shared by the adapter's list and retrieve paths."""
import hashlib
import re
from html.parser import HTMLParser


class ExtractText(HTMLParser):
    def __init__(self, html, attachment_urls):
        super().__init__()
        self.attachments = {url.rstrip("/") for url in attachment_urls}
        self.in_file = False
        self.in_pre = False
        self.pre_count = 0
        self.outside = False
        self.parts = []
        self.literal = []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.in_file = (dict(attrs).get("href") or "").rstrip("/") in self.attachments
        elif tag == "pre":
            self.in_pre = True
            self.pre_count += 1
        elif tag == "br":
            self.handle_data("\n")

    def handle_endtag(self, tag):
        if tag == "a":
            self.in_file = False
        elif tag == "pre":
            self.in_pre = False
        if tag in ("p", "div", "li", "h1", "h2", "h3", "pre", "tr"):
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)
        if self.in_pre:
            self.literal.append(data)
        elif not self.in_file and data.strip():
            self.outside = True

    def text(self):
        # Imported sources use a single pre plus optional file links.
        # Do not trim the source or hash a generated attachment caption.
        if self.pre_count == 1 and not self.outside:
            value = "".join(self.literal)
        else:
            value = "".join(self.parts).strip()
        return value.replace("\r\n", "\n").replace("\r", "\n")


def page_text_fields(html, attachment_urls=(), include_text=False):
    text = ExtractText(html or "", attachment_urls).text()
    fields = {"text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}
    if include_text:
        fields["text"] = text
    return fields


def scan_text(rows, args, details, version, urls):
    """One bounded segment. Continue after the last inspected row, even with zero hits."""
    text = args["text"]
    hits = []
    scanned = size = 0
    last = None
    more = False
    pattern = re.compile(re.escape(text), re.IGNORECASE)
    for row in rows:
        if len(hits) >= args["limit"] or scanned >= 200 or size >= 8_000_000:
            more = True
            break
        last = str(row.id)
        scanned += 1
        html = row.description_html or ""
        size += len(html.encode())
        body = " ".join(ExtractText(html, urls.get(row.id, ())).text().split())
        match = pattern.search(body)
        if match or pattern.search(row.name) or pattern.search(row.external_id or ""):
            start = max(0, match.start() - 90) if match else 0
            end = match.end() + 110 if match else 200
            hits.append(dict(**details(row), snippet=body[start:end], matched="text" if match else "metadata",
                             version=version(row)))
    return dict(status="ok", scanned=scanned, results=hits, next_cursor=last if more else None)


class QueueBlocks(HTMLParser):
    """Keep section boundaries. A column heading in the topics table is not a section."""
    def __init__(self):
        super().__init__()
        self.blocks = []
        self.parts = []
        self.heading = False
        self.skip = 0

    def flush(self):
        line = " ".join("".join(self.parts).split())
        if line:
            self.blocks.append(("heading" if self.heading else "text", line))
        self.parts.clear()

    def handle_starttag(self, tag, attrs):
        if tag in ("table", "pre", "nav"):
            self.skip += 1
            if self.skip == 1:
                self.flush()
                self.blocks.append(("boundary", ""))
        elif not self.skip:
            if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
                self.flush()
                self.heading = True
            elif tag in ("br", "p", "li", "div", "hr"):
                self.flush()
                if tag == "hr":
                    self.blocks.append(("boundary", ""))

    def handle_endtag(self, tag):
        if tag in ("table", "pre", "nav"):
            self.skip = max(0, self.skip - 1)
        elif not self.skip:
            if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
                self.flush()
                self.heading = False
            elif tag in ("p", "li", "div"):
                self.flush()
            elif tag in ("ol", "ul"):
                self.flush()
                self.blocks.append(("boundary", ""))

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


OWNER = re.compile(
    r"^[🔴🔹•#\s]*(?:\d+[.)]\s*)?(?:(?:что\s+)?жд[ёе]т владельца|нужно решение|"
    r"waiting for owner|owner decisions)(?:\s*\(\d+\))?(?:\s*[:—–-]\s*|$)", re.I)


def owner_excerpt(html):
    parser = QueueBlocks()
    parser.feed(html or "")
    parser.close()
    parser.flush()
    blocks = parser.blocks
    for kind in ("heading", "text"):
        for i, (role, line) in enumerate(blocks):
            if role != kind or not (marker := OWNER.match(line)):
                continue
            inline = line[marker.end():]
            if inline:
                return inline[:350]
            items = []
            for tag, item in blocks[i+1:]:
                if tag != "text" or OWNER.match(item):
                    break
                items.append(item)
                if sum(map(len, items)) >= 350:
                    break
            if items:
                return "\n".join(items)[:350]
    return ""


def brief_excerpt(html, key):
    if key == "queue":
        return owner_excerpt(html)
    lines = [line.strip() for line in ExtractText(html or "", ()).text().splitlines() if line.strip()]
    labels = {"vision": "цель|goal|purpose", "roadmap": "текущий этап|сейчас|current stage|current phase",
              "rules": "главный источник|source of truth"}
    if key not in labels:
        return ""
    for i, line in enumerate(lines):
        marker = re.match(r"^(?:" + labels[key] + r")(?:\s*[:—-]\s*|$)", line, re.I)
        if marker:
            return (line[marker.end():] or (lines[i+1] if i+1 < len(lines) else ""))[:350]
    return ""
