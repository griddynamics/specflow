# graphico

A terminal launcher for running Graphico locally: it starts the stack, feeds it your files, builds the graph and the
plan, and connects your coding agent. Design: `docs/graphico-cli/design.md`.

## Install

From the repo root (needs Docker with Compose 2.24 or newer, and uv):

```sh
make cli-install        # uv tool install --editable ./cli; do this before `graphico connect`
```

## First run

```sh
graphico doctor         # what is missing, one fix per line
graphico setup          # secrets, LLM gateway (URL, key, 3 models), local issuer key
graphico up             # postgres, issuer, api, mcp (compose project "graphico", ports 8100 and 8102)
graphico connect claude # or: codex, print; --scope user|project|local (needs `make cli-install` first)
cd ~/work/my-docs
graphico project new my-project
graphico add docs/ specs/
graphico build --wait
```

Without a terminal, `graphico setup --non-interactive` reads flags (`--llm-gateway-url ...`) or `GRAPHICO_*` env
variables (`GRAPHICO_LLM_GATEWAY_URL`, `GRAPHICO_LLM_GATEWAY_API_KEY`, `GRAPHICO_GRAPH_LLM_MODEL`,
`GRAPHICO_GRAPH_SMALL_MODEL`, `GRAPHICO_GRAPH_EMBEDDING_MODEL`).

## Commands

| Command | Does |
|---|---|
| `graphico` | status and next step (the TUI opens here in a terminal) |
| `doctor [--json]` | checks with one-line fixes |
| `setup [--non-interactive]` | writes `.env.local`, creates the issuer key |
| `up [--build]` / `down` / `logs [svc]` | the `graphico` compose project |
| `reset [--yes]` | stop the stack and delete its local data (`graphico-*` volumes only); for a fresh start or after `.env.local` was regenerated |
| `status [--json]` | stack, project, sources, graph, gaps, plan, next step |
| `token [--audience api\|mcp] [--headers]` | a 1 h token from the local key |
| `connect claude\|codex\|print [--scope]` | register the MCP server (tokens are fetched per connection) |
| `project [new NAME \| use ID]` | bind this folder; installs the agent skills |
| `add PATH...` | upload files and folders |
| `build [--wait]` / `plan [--wait]` | start and follow |
| `skills [install]` | install skills here / show which tool MCPs the agent has |

Secrets stay in the repo `.env.local`; `~/.graphico/` holds the issuer key (0600) and non-secret state.
`GRAPHICO_HOME` moves that folder.

## Terminal UI

`graphico` in a terminal opens the TUI (a view over the commands above; screens in `docs/graphico-cli/screens.md`).
First run opens the setup wizard. Home keys: `s` stack, `f` sources, `g` graph, `i` integrations, `,` settings,
`q` quit; `ctrl+p` is the command palette, `esc` is back everywhere. `NO_COLOR` is honoured; 80x24 is the minimum
(the graph glyph hides below 100 columns). Code: `cli/src/graphico_cli/tui/`; palette in `graphico.tcss` and `theme.py`.

## Develop

`make cli-check` runs lint and tests.
