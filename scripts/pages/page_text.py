"""Pure text extraction shared by the adapter's list and retrieve paths."""
import hashlib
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
