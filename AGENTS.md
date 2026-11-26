# AGENTS.md — fks-mcp

The FKS edge ladder as MCP tools (Python): an agent (Claude Code, Claude Desktop) can do edge research through the platform's API v1 (fks-web `/api/v1`) with a personal access token. Tools: `ladder`, `hypothesis_get` / `experiment_get`, `datasets`, `alerts`.

## Shared context

Read the shared agent context first: `soul.md` and `memory.md` (especially §5–§6) in the [agents repo](https://github.com/nuniesmith/agents).

## Rules

- This is a **research** surface. Edges on the ladder are records with verdicts, not trading instructions: every current edge is research-only (**do not paste** into live trading), and a rejected hypothesis stays rejected — surfacing it through a tool does not reopen it.
- The personal access token is a credential: never print it, log it, or commit it. Presence and length only.
- Keep tool outputs faithful to the API: verdicts, trial counts and health states must be reported as the platform recorded them, not summarised into something stronger.
- Tests: `tests/` via the repo CI (`test.yml`). A PR is ready only when its own CI is green on its own head.
