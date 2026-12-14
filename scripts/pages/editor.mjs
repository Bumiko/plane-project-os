// Use the exact editor bundled with Plane, in an isolated networkless process.
import {readFileSync} from "node:fs";
import {getBinaryDataFromDocumentEditorHTMLString as encode,
        getAllDocumentFormatsFromDocumentEditorBinaryData as decode} from "@plane/editor/server";
import * as Y from "yjs";
const {name, description_html, base, append} = JSON.parse(readFileSync(0, "utf8"));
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
let binary = encode(description_html, name);
// Keep the CRDT lineage. An older browser must not merge the whole old text back as a second document.
if (base) {
  const doc = new Y.Doc(), fresh = new Y.Doc();
  Y.applyUpdate(doc, Buffer.from(base, "base64"));
  Y.applyUpdate(fresh, binary);
  doc.transact(() => {
    for (const field of append ? ["default"] : ["default", "title"]) {
      const dst = doc.getXmlFragment(field);
      const src = fresh.getXmlFragment(field);
      if (!append) dst.delete(0, dst.length);
      dst.insert(dst.length, src.toArray().map(copyNode));
    }
  });
  binary = Y.encodeStateAsUpdate(doc);
}
// Compare the plain Yjs title. The editor returns HTML entities in titleHTML.
const stored = new Y.Doc();
Y.applyUpdate(stored, binary);
const title = stored.getXmlFragment("title").toArray()
  .flatMap(heading => heading.toArray())
  .flatMap(text => text.toDelta())
  .map(part => part.insert)
  .join("");
const {contentJSON, contentHTML} = decode(binary, false);
if (!contentHTML || title !== name) throw new Error("editor roundtrip failed");
process.stdout.write(JSON.stringify({html: contentHTML, json: contentJSON,
                                     binary: Buffer.from(binary).toString("base64")}), () => process.exit(0));
