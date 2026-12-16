# Plane Project OS

Run projects in self-hosted Plane with AI agents and a traceable decision history. Start with the vision, the roadmap, and the work in progress. Use Pages for source material and the archive view for completed work.

A decision can be traced from a meeting excerpt or PDF to a roadmap change and its affected tasks. The agent can report what changed, why, and which revisions show the change.

## Quick start

1. Use a self-hosted **Plane Community Edition 1.5.1** instance. Create a workspace, a project named **SKILLS**, and a test project named **MCPTEST**. Enable Pages in those projects and issue a Plane API token for an account with access.
2. On the Plane host, follow [the installation guide](docs/install.md) to install the stdio MCP server and the Pages adapter. Set your URL and identifiers using [.env.example](.env.example).
3. Run `python scripts/seed.py library` and `python scripts/seed.py demo` in the configured environment. The seed uses invented data. It does not overwrite existing pages. Connect your MCP client and call `project_guide(section="skill")`.
4. Follow [the demo walkthrough](docs/demo.md). For recurring reviews, use [the scheduling guide](docs/scheduling.md) and its daily and nightly review prompt.

The source and roadmap are regular Plane Pages. Page edits use the last-read version and retain the reason for the change. File uploads support up to 5 MiB for pages visible to the project. The history includes MCP writes and snapshots observed on reads. Changes made between observations in Plane's own editor may be absent from that history.

## A working session

After reading the guide, use `project_brief` for the current focus, `page_search` for decisions and `page(action="retrieve", key="roadmap", format="text")` to open a Page without looking up its UUID. Use `queue` and `queue/...` to hold ideas until someone commits to doing the work. [The workflow guide](docs/workflow.md) covers concurrent additions, batch previews, visibility warnings, task verification and legacy migrations.

## File import and navigation

Use `plane-import <project-uuid> ./notes.txt --send` with the client and server at version 0.4.0. The client sends the file bytes directly to `page_import`. A connected agent can also supply a source page UUID and attachment UUID from the same project. See [the file and navigation examples](docs/demo.md). The server needs the importer extra for PDF extraction.

A remote agent can save a transcript or a file without installing anything on the user's computer. `page_import` takes exactly one source: `text` (a ready transcript with a `.txt`, `.md` or `.csv` filename), `data_base64` from a program, `source_url` (a direct HTTPS link to the file), `drive_file_id` (or a drive.google.com link in `source_url`), or an existing attachment. For a PDF scan, make one call with the scan as the source and `transcript="<ready text>"`: the page gets the text and the verified original. `page_attachment(action="upload")` accepts the same remote sources and an optional `sha256` checked before writing. Responses include a `summary` with the page URL, file name, size and the SHA-256 confirmed by the adapter. See [the workflow guide](docs/workflow.md#save-files-from-a-remote-agent).

`page_index` previews or publishes a table of contents. It puts the vision and roadmap first and groups source links below them. Existing project Pages keep their URLs. Plane CE 1.5.1 restricts its page detail query to root pages, so this release leaves the native parent field untouched. The navigation Page uses Russian headings in this release.

## What is included

- An MCP layer on Plane's official server, with project-scoped tools, task upsert, search, relations and request limits.
- A host-side adapter for native CE Pages, including edits, attachments and revisions.
- Three public templates for the project model, agent skill and reviewer. An installation stores them in its own Plane.
- A sample project, review prompts and automated tests.

## Origin and support

The project grew out of a self-hosted workflow that used meeting notes, owner decisions, and research to keep projects current. It builds on [Plane Community Edition](https://github.com/makeplane/plane) and the [official Plane MCP server](https://github.com/makeplane/plane-mcp-server). Plane Project OS is an independent project. See [the upstream notes](docs/upstream.md) for the interface gap it addresses and the suggested upstream contribution.

The adapter is tied to the internals of CE 1.5.1. Retest it before upgrading Plane. Other editions and versions are outside the tested setup. This repository ships a self-hosted service. For an MCP client that can only connect over HTTP, deploy an authenticated stdio-to-MCP gateway and use that gateway's URL.

Licensed under AGPL-3.0-only. Dependencies keep their respective licenses. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
