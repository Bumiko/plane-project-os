# Upstream notes

Plane Project OS grew out of a project workflow for a team running its own Plane. The team wanted agents to keep project Pages, decisions and work items connected. The system uses the official MCP server as a dependency.

The official MCP has page actions. On the self-hosted CE 1.5.1 setup used to develop this project, the public API does not implement the corresponding project Pages routes. The standalone adapter in this repository uses the CE host's internal Page models, permission checks and editor. Its compatibility depends on that deployment.

The first upstream change I would propose is better feature guidance for affected self-hosted users. Make the edition mismatch diagnosable and document the supported API surface. A public Pages API in CE would let clients use a supported interface for page operations.

Existing discussions:

- [Project page tools return a 404 on self-hosted CE](https://github.com/makeplane/plane-mcp-server/issues/163)
- [Public API parity for Community Edition](https://github.com/makeplane/plane/issues/10135)

The project workflow, source links and review prompts belong to Plane Project OS. We are sharing these independently so teams can use them with their own Plane instance.
