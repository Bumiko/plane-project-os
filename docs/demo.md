# Follow a decision through Plane

Run `python scripts/seed.py demo` with the MCP instance's environment. It seeds only the configured **MCPTEST** project. The example is an invented community garden.

1. Open the Pages tab in MCPTEST. Read the meeting source, vision and roadmap. Confirm that the roadmap links to the passage about timing.
2. In your connected MCP client, say: “In MCPTEST, create an action to ask for the garden key. Use the kickoff decision as the source and link the exact page. Report what you wrote.”
3. Say: “The owner confirmed the first tour is Saturday, June 12. Save that as a new source, update the Roadmap and flag any tasks it affects. Show before and after.”
4. Open the Roadmap from the same URL and ask the agent to retrieve the previous version and explain the difference. The response should cite the new source, the original revision and the saved revision.
5. For an attachment test, run `plane-import <MCPTEST UUID> ./a-sample-file.pdf --send` with the MCP service environment and importer extra. Confirm the file link in the resulting source page. Use a fixture you have permission to share.

The scheduled-review prompt can be run manually against MCPTEST for this walkthrough. Keep the production schedule limited to the projects you authorize.
