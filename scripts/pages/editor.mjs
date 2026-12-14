// Use the exact editor bundled with Plane, in an isolated networkless process.
import {getBinaryDataFromDocumentEditorHTMLString as encode,
        getAllDocumentFormatsFromDocumentEditorBinaryData as decode} from "@plane/editor/server";
import * as Y from "yjs";
// Y.XmlElement.clone() only copies string attributes. Keep heading levels,
// list start numbers and other non-string attributes during edits.
function copyNode(node) {
  if (!(node instanceof Y.XmlElement)) return node.clone();
  const copy = new Y.XmlElement(node.nodeName);
  for (const [key, value] of Object.entries(node.getAttributes())) {
    copy.setAttribute(key, value);
  }
  copy.insert(0, node.toArray().map(copyNode));
  return copy;
}
// Docker delivers stdin in chunks on a nonblocking pipe. Wait for EOF before
// decoding UTF-8 so a split multibyte character or a slow writer is safe.
let stage = "stdin_read";
try {
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  stage = "stdin_parse";
  const {name, description_html, base, append, operation, digest, heading} = JSON.parse(Buffer.concat(chunks).toString("utf8"));
  stage = "html_encode";
  let binary = encode(description_html, name);
  // Keep the CRDT lineage. An older browser must not merge the whole old text back as a second document.
  if (base) {
    stage = "base_decode";
    const doc = new Y.Doc(), fresh = new Y.Doc();
    Y.applyUpdate(doc, Buffer.from(base, "base64"));
    Y.applyUpdate(fresh, binary);
    stage = "merge";
    let position = null;
    if (operation) {
      // The receipt travels in the same Yjs update as the insertion.
      const ledger = doc.getMap("mcp-append-v1");
      if (ledger.has(operation)) {
        throw new Error(ledger.get(operation) === digest ? "already_applied" : "operation_conflict");
      }
      if (heading) {
        const nodes = doc.getXmlFragment("default").toArray();
        const marks = nodes.map((n, i) => ({n, i})).filter(({n}) => n.nodeName === "heading");
        const matches = marks.filter(({n}) => n.toArray().map(t =>
          t.toDelta().map(x => x.insert).join("")).join("").trim() === heading);
        if (matches.length !== 1) throw new Error("heading_conflict");
        const {n, i} = matches[0];
        position = marks.find(m => m.i > i && m.n.getAttribute("level") <= n.getAttribute("level"))?.i;
      }
      ledger.set(operation, digest);
    }
    doc.transact(() => {
      for (const field of append ? ["default"] : ["default", "title"]) {
        const dst = doc.getXmlFragment(field);
        const src = fresh.getXmlFragment(field);
        if (!append) dst.delete(0, dst.length);
        dst.insert(position ?? dst.length, src.toArray().map(copyNode));
      }
    });
    binary = Y.encodeStateAsUpdate(doc);
  }
  // Compare the plain Yjs title. The editor returns HTML entities in titleHTML.
  stage = "verify";
  const stored = new Y.Doc();
  Y.applyUpdate(stored, binary);
  const title = stored.getXmlFragment("title").toArray()
    .flatMap(heading => heading.toArray())
    .flatMap(text => text.toDelta())
    .map(part => part.insert)
    .join("");
  stage = "render";
  const {contentJSON, contentHTML} = decode(binary, false);
  if (!contentHTML) throw new Error("empty_html");
  if (title !== name) throw new Error("title_mismatch");
  process.stdout.write(JSON.stringify({html: contentHTML, json: contentJSON,
                                       binary: Buffer.from(binary).toString("base64")}), () => process.exit(0));
} catch (err) {
  // Return known codes only. Editor messages and stack traces can contain private content.
  const code = ["title_mismatch", "empty_html", "already_applied", "operation_conflict", "heading_conflict"].includes(err.message) ? err.message
    : err instanceof RangeError ? "range_error"
    : err instanceof TypeError ? "type_error" : "conversion_failed";
  process.stdout.write(JSON.stringify({error: {stage, code}}), () => process.exit(0));
}
