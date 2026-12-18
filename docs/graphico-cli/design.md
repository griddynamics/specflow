---
type: Design
title: "graphico local launcher: design"
description: "A terminal launcher that runs Graphico locally without the web frontend: decisions, local sign-in, integrations, commands"
status: draft
tags: []
---
# Graphico local launcher (`graphico`): design

A terminal app for one person who wants to run Graphico locally, on a laptop or in a
headless cloud session, without the web frontend. It sets the stack up, keeps it running,
feeds it local files and shows progress. All reasoning work (gaps, plan reading, stories)
happens in the user's agent through the existing MCP server.

The engine stays untouched: the launcher is a new client of the existing REST API, MCP
server and `docker-compose.yml`.

## Decisions

| # | Decision | Why |
|---|---|---|
| D1 | Docker only, no bare-process mode | Engine needs Postgres+pgvector, Keycloak, Docling/torch. The old process mode cost ~700 LOC for little gain. |
| D2 | No Keycloak, no browser sign-in: `postgres api mcp` + a static key server (`issuer`, busybox, ~4 MB) | Keycloak is the heaviest and slowest part and needs a browser. See "Local sign-in". |
| D3 | `graphico` is the local token issuer; Claude Code gets tokens through `headersHelper` | `graphico token --headers` mints a 1 h token per connection. Works headless and in cloud sessions. |
| D4 | Secrets and engine config stay in repo `.env.local` | Same file `make up` and the engine read. Launcher edits it in place, keeps other keys, never prints values. |
| D5 | `~/.graphico/config.json` holds launcher state only | Repo root (so `graphico` runs from any folder), connected clients, UI prefs. No secrets. |
| D6 | Folder binding reuses `.specflow/config.json` | The MCP `select_project` prompt already reads and writes it; agent and launcher agree on the project. |
| D7 | Local files enter through the launcher (`graphico add`), never through MCP | MCP runs in a container with no filesystem; sending bytes through an agent burns tokens. Agents call `graphico add` from Bash. |
| D8 | External tools are reached through the user's own MCPs, driven by skills we install | Agent imports from Notion, Confluence, Drive... into `materials/`, then `graphico add`. Agent exports the plan to Jira/Linear with their MCP. Engine OAuth integrations need the web callback, so they stay web-only. See "Integrations". |
| D9 | Our MCP is the graph and its processes; the launcher runs the stack | Launcher: build graph, start plan, show progress. Our MCP: answer gaps, gap runs, spec/plan reading, stories. No gap Q&A screen in the TUI. |
| D10 | Every action is a CLI subcommand; the TUI is a view over them | Cloud sessions are driven by an agent through Bash (no TTY). `graphico` without a TTY prints status and the next step. |
| D11 | Python + Textual 8.x, own package `cli/`, installed with `uv tool install --editable ./cli` | Proven by the old TUI; editable install resolves the repo root; no backend imports, no torch in the launcher. |

## Split of functions

| Launcher (CLI + TUI) | Agent via MCP |
|---|---|
| doctor, setup keys, start/stop/update stack, logs | list/answer gaps (`answer_gaps` prompt), start gap run |
| sign-in token, connect Claude Code / Codex | search spec, trace, evidence, briefs |
| create/select project, bind folder | plan tasks, stories, claim/complete |
| add local files and folders | import from Notion, Confluence, Drive... (their MCP + our skill) |
| install skills, show MCP status per tool | export plan to Jira / Linear (their MCP + our skill) |
| build graph, start plan, progress | |
| counts only: nodes, open gaps, plan state | |

## Commands

| Command | Does |
|---|---|
| `graphico` | TUI (first run opens setup). No TTY: status + next step |
| `graphico doctor [--json]` | Docker, daemon, Compose ≥ 2.24 (`!reset`), Docker memory, free ports 5433/8000/8002, key file mode, disk, `.env.local` keys, LLM gateway reachable, `claude`/`codex` present. Each failure has a one-line fix |
| `graphico setup [--non-interactive]` | Runs `scripts/env-local.sh write`, then asks LLM gateway URL, key and the 3 graph models. Non-interactive reads flags or `GRAPHICO_*` env |
| `graphico up / down / status [--json] / logs [svc]` | `docker compose -f docker-compose.yml -f config/compose.local-issuer.yaml --env-file .env.local up -d --wait postgres issuer api mcp`; health from `/readyz` |
| `graphico token [--headers]` | Mint a 1 h token with the local key; `--headers` prints `{"Authorization": "Bearer ..."}` |
| `graphico connect [claude\|codex\|print]` | Claude Code: `claude mcp add-json` with `headersHelper: graphico token --headers`, user scope. Codex: TOML table. `print`: snippet to paste |
| `graphico project [new NAME \| use ID]` | Create or pick a project, write `.specflow/config.json` in the current folder |
| `graphico add PATH...` | Upload batch (start, files, end). Skips unsupported formats with a list; re-adding a file is a no-op |
| `graphico build [--wait]`, `graphico plan [--wait]` | Start graph build or plan, follow progress |
| `graphico skills [install]` | Install or refresh the project skills; list which tool MCPs the agent has |

## TUI

- **Splash** (≤ 1 s, any key skips): gradient GRAPHICO wordmark drawn over a small graph that
  grows node by node. GD brand tokens from `docs/design-system`.
- **Home**: left, a live graph glyph (ambient before the first build, then density from real
  node and gap counts). Right, the pipeline stepper `Setup · Stack · Project · Sources · Graph
  · Gaps · Plan`, one state word each. Footer: the next action and its key. Gaps row says how
  many are open and the line to give the agent ("answer gaps").
- **Setup**: doctor, keys, start stack, connect agent, project. Re-runnable.
- **Stack**: services, health, log tail, restart (recreates the services, so `.env.local` changes apply). A
  failed start, restart or update names why a service stopped, from its log (for example
  `api stopped: config.validation.failed: ATLASSIAN_API_TOKEN`).
- **Sources**: project files; add from the current folder (tree picker), upload progress. The API knows a file
  only by its name, so `.specflow/uploads.json` records which relative path went into which upload batch (and
  whether its content was already in the project); a same-named file elsewhere stays addable.
- **Settings**: `.env.local` masked, Required (with `GRAPH_EMBEDDING_DIM`) then Optional; blank keeps a secret,
  an emptied value (or ctrl+d) removes it; groups the engine refuses when partly set are checked before saving;
  "open in $EDITOR".
- `esc` = back on every screen; `ctrl+p` palette lists every command.

## Reuse from the old TUI (`git show 600c2313:<path>`)

| Old | New |
|---|---|
| `mcp_server/tui/mcp_clients.py` | `connect.py`: probe CLIs, write configs (switch to HTTP + headersHelper) |
| `mcp_server/tui/onboarding.py` | setup wizard steps |
| `mcp_server/tui/config.py` | masked edit, keep-other-keys writer (target `.env.local`) |
| `mcp_server/services/local_env.py` | Docker checks, compose up/down, repo-root resolution |
| `mcp_server/tui/poller.py`, `constants.py` | build/plan poller, state symbols |
| `mcp_server/tui/app.py` | Confirm/Message/StartContainers/Settings screens, CSS |
| `mcp_server/cli.py` | argparse layout, guarded Textual import, reinstall hint |

Dropped: Dashboard, WorkspaceMessages, Events, Sessions screens; process runtime; LLM tiers.

## Integrations

The user's agent already has (or can add) official MCPs for Notion, Atlassian, Linear, Google
Drive, GitHub... We never hold their tokens. We give the agent skills and give the user a
screen that says what is ready.

**Skills**, written into the bound folder's `.claude/skills/` by `graphico project` (Codex
path checked at build time). Three, each with one reference file per tool so the agent loads
only what it needs:

| Skill | Does |
|---|---|
| `graphico` | How to work here: our MCP for the graph and gaps, `graphico add/build/plan` from Bash |
| `graphico-import` | Find the tool's MCP; fetch the pages/issues/files asked for; save to `materials/<tool>/` as Markdown with `source_url` front matter (binary files as-is: PDF, DOCX, XLSX); run `graphico add materials/<tool>`. If the MCP is missing, say how to add it |
| `graphico-export-plan` | Read tasks through our MCP (`list_tasks`, `get_task_brief`); create or update issues with the Jira/Linear MCP. Idempotent: each issue carries `graphico:<task id>`; search it before creating |

The skills check MCP presence at run time, so they stay right when the user adds an MCP
later.

**Detection** (hint only): `claude mcp list` and `~/.codex/config.toml`, matched by server
URL/name. Unknown is shown as `UNKNOWN`, never as missing.

**Per tool**, kept in one table in `cli/` (URL, `claude mcp add` line, docs link): Notion,
Confluence, Jira, Linear, Google Drive, GitHub, Box, Dropbox. URLs verified at build time.

## Local sign-in

The engine already verifies any OIDC issuer by config (`OIDC_ISSUER`, `AUTH_JWKS_URL`,
audiences, claim rules in `backend/src/auth/`). The launcher becomes that issuer for the
local stack. **No engine code changes; the verification path is the same one production
runs** (signature, issuer, audience, expiry, verified email). There is no "auth off" mode.

- `graphico setup` generates an RS256 key pair and a stable user id. Private key:
  `~/.graphico/issuer/private.pem`, mode 0600. Public JWKS (+ a static
  `openid-configuration`): `~/.graphico/issuer/public/`.
- `issuer` container (busybox httpd) serves `public/` read-only on the compose network only,
  no host port. `AUTH_JWKS_URL=http://issuer/jwks.json`, `OIDC_ISSUER=http://issuer`.
- `graphico token` signs a 1 h token with the claims the engine requires (`iss`, `aud` for
  API or MCP, `sub`, `email`, `email_verified`, client id, `exp`). Nothing long-lived is
  stored; each MCP connection gets a fresh token.
- The override lives in `config/compose.local-issuer.yaml` (adds `issuer`, `!reset`s the
  Keycloak `depends_on`, sets the auth env). Only `graphico up` passes it.

Production is untouched: no engine code, no Helm values, no realm change. `make up`
(team dev with Keycloak and the web UI) is unchanged. All ports stay on 127.0.0.1.

Hardening, cheap: `make validate` check that no deploy values reference the local issuer;
`graphico doctor` warns if the private key is readable by others.

## Repo changes outside `cli/`

- `config/compose.local-issuer.yaml` (new).
- `Makefile`: `cli-install`, `cli-check`. `AGENTS.md`: layout line for `cli/`.
- Validation lint covers `cli/`.

## Plan (one PR, branch `fix/graphico-launcher`)

| Phase | Who | Output |
|---|---|---|
| 1 | Sonnet | `cli/` package, CLI commands, local issuer + override, unit tests. Verifies: minted token accepted by MCP and REST; prebuilt images pullable (else build) |
| 2 | Sonnet | Textual TUI over phase 1 functions, pilot tests |
| 3 | Sonnet QA | Fresh run: doctor, setup, up, connect, add sample docs, build; findings as JSON |
| 4 | Main session | Review, `make check`, `make validate`, PR |

## Later

Optional web UI toggle (`graphico up --web`); `graphico add --watch`; MCP tools to start a graph
build or plan, if agents should not use Bash; re-import only what changed; Homebrew tap.
