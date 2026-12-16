# Follow a decision through Plane

Run `python scripts/seed.py demo` with the MCP instance's environment. It seeds only the configured **MCPTEST** project. The example is an invented community garden.

1. Open the Pages tab in MCPTEST. Read the meeting source, vision and roadmap. Confirm that the roadmap links to the passage about timing.
2. In your connected MCP client, say: “In MCPTEST, create an action to ask for the garden key. Use the kickoff decision as the source and link the exact page. Report what you wrote.”
3. Say: “The owner confirmed the first tour is Saturday, June 12. Save that as a new source, update the Roadmap and flag any tasks it affects. Show before and after.”
4. Open the Roadmap from the same URL and ask the agent to retrieve the previous version and explain the difference. The response should cite the new source, the original revision and the saved revision.
5. For an attachment test, run `plane-import <MCPTEST UUID> ./a-sample-file.pdf --send` with the MCP service environment and importer extra. Confirm the file link in the resulting source page. Use a fixture you have permission to share.

The scheduled-review prompt can be run manually against MCPTEST for this walkthrough. Keep the production schedule limited to the projects you authorize.

## Import an existing file

To reuse an attachment, call `page_attachment(action="list", project_id=..., page_id=...)` and pass its UUID to `page_import` with this payload.

```json
{
  "project_id": "<project UUID>",
  "source_page_id": "<page UUID>",
  "attachment_id": "<attachment UUID>",
  "change": {"reason": "Keep a searchable source for the opening decision"}
}
```

A client can send `filename`, `data_base64` and the original `sha256` instead of the two attachment identifiers. Use a file-aware client or the CLI to supply the bytes. The MCP server has no access to paths on the client's computer.

The supported source formats are UTF-8 TXT, MD, CSV and text PDFs. For scans, supply a prepared transcription: `transcript` in the same `page_import` call or `--transcript` in the CLI. A remote agent can pass `text`, `source_url` or `drive_file_id` instead of bytes, see [the workflow guide](workflow.md#save-files-from-a-remote-agent). The original file limit is 5 MiB. Escaped HTML is limited to 400,000 characters. Verify `file_sha256` against the original bytes. `text_sha256` covers extracted text normalized to LF. `content_sha256` covers UTF-8 of the stored `description_html`, including file links. `version` guards writes against stale reads.

A server with a shared state directory serializes page mutations. If a write returns `busy`, wait for `retry_after`. An import can create its page before an attachment fails. Inspect the returned source ID and use the same key when resuming. If a response is lost, check the existing page and files before another write.

## Publish a table of contents

Call `page_index(project_id=..., action="preview")`. Inspect the proposed links. The tool includes project-visible pages and classifies them by key and title. Use `action="publish"` and `change.reason` to create one navigation Page. Supply its current `expected_version` from preview on subsequent publishes. This regenerates the entire index. Keep hand-written material on separate Pages. Refresh after adding sources, and favorite the index in Plane for quick access.

Keys starting with `source/session-`, `source/report-`, `source/repo-`, and `source/meeting-` take precedence over the title. Titles remain a fallback for older keys.

## Verify many pages

Call `page(action="list", project_id=..., per_page=50)` and follow `next_cursor` as `cursor` until empty. Each row has `text_sha256`. Compare it to SHA-256 of the retrieved `text` encoded in UTF-8 with LF line endings. Imported single-preformatted-block sources preserve spaces and edge newlines and exclude appended attachment captions. For formatted pages the digest covers the rendered text, which can differ from the original Markdown.

For a converter refusal, inspect `stage`, `code`, `reason` and `html_bytes`. A failure at `base_decode` concerns the stored editor state. A failure at `html_encode` concerns conversion of the supplied HTML. If the outcome is unknown, read the page before any retry.
