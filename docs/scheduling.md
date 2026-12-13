# Day and night reviews

Set up a recurring task in your MCP-capable agent runner. Give it [the review prompt](../templates/scheduled-review.md) and define the specific Plane workspace or projects it may inspect. The prompt is independent of the scheduler. No recurring process starts when the MCP server launches.

A simple schedule in the team's timezone is 14:00 for new decisions and open issues, and 03:00 for a deeper review. A Sunday night run can also check older sources and the archive. Keep the first run read-only to see what it flags. Enable corrections in the runner's instructions when the team is ready, and choose the projects it may change. Each run fetches the current rules from the three library Pages. Use [the review report](../templates/checker.md) to check coverage and results.
