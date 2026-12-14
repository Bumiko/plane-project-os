# Project workflow

Use the project's UUID for project_id. Read the guide first and verify the target project and audience. On an existing installation update the three SKILLS Pages from the templates after reviewing local customizations. The seed command only creates Pages.

## Find evidence

- Call project_brief after project_guide. The brief reads marked excerpts and up to five current tasks. See templates/skill.md for the markers. Missing excerpts stay empty. Pass next_task_cursor to task_search with view=current and projects=[project_id].
- Use page_search with text and optionally limit (1–50). It searches visible titles, keys and extracted text. Files need a text excerpt. Follow next_cursor with the same project and query even after an empty segment. The scan uses keyset pagination over a live dataset.
- Use page retrieve with page_id or key. The default external_source is project-os-pages. Select format=text or html for a compact response. Omit format for both. For slices send limit, then offset=next_offset with the first expected_version. Restart on conflict. Verify text_sha256 against extracted UTF-8 text with LF. HTML whitespace may change. content_sha256 covers stored HTML, file_sha256 covers the original.
- The skill_version stamp identifies the latest guide observed by this installation. Read the guide again before a write series. connection groups requests by server session. A shared gateway may pool sessions, so it cannot identify a human. The agent field is self-reported.

## Change only what was approved

- Run write_check on proposed text before publication. It reports possible emails, IPv4 addresses and phones without returning values. Review actual project visibility and original files separately. Post-write visibility_warnings do not prevent disclosure.
- Use page_append with page_id, a stable operation_id, a small description_html fragment and change.reason. Optional heading targets the end of a unique top-level section. The bridge serializes MCP writes and checks the live version at commit. A Yjs receipt records the operation with the insertion. A replay acknowledges that receipt. Read the Page to verify the current content. Do not assume receipts survive an external replacement of the complete editor state.
- Use task_batch with action=preview, change.reason and 1–50 records containing external_source and external_id. The plan binds the request, not a database snapshot. Supplying name permits creation. Omit it for updates only. Inspect the preview, send action=apply and the same inputs with plan. Continue at next_offset. Up to three ordinary upserts run per call under the process budget. A stopped response includes inspect_index. Previous successes remain committed. Check their receipts before resuming.
- document_migrate previews a legacy card against a visible Page in the same project. Verify keys, original content, references, attachments and visibility. After explicit approval, submit action=apply, the same IDs, plan and change.reason. This adds a link and sets the single cancelled state. Different content or unverified file metadata requires manual review. Retain the old record.
- Use project_current in preview mode to review a generated list of current tasks. Publish with change.reason and the latest expected_version for updates. This creates a regular snapshot Page with key current. Refresh it when tasks change. Refresh page_index separately for navigation. Both generated Pages replace their entire body on publish.
