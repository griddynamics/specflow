---
type: Design
title: "graphico: screen mockups"
description: "Terminal UI mockups for the graphico launcher, screen by screen"
status: draft
tags: []
---
# graphico: screen mockups

Conventions on every screen: `esc` back, `ctrl+p` command palette, `q` quit (home only).
Lists show one state word; details open on `enter`.

Flow:

```
splash ─▶ first run? ──yes──▶ Setup wizard ──▶ Home
                └──no───────────────────────────▶ Home
Home ─▶ Stack │ Sources │ Graph │ Agent │ Integrations │ Settings   (each: esc ▶ Home)
```

---

## Splash (up to 1 s, any key skips)

Wordmark in a teal→violet gradient. Nodes appear one by one and edges draw between them.

```
                    ●───────●
                   ╱ ╲       ╲
                  ●   ●───●   ●
                       ╲ ╱
   ██████  ██████   █████  ██████  ██   ██ ██  ██████  ██████
  ██       ██   ██ ██   ██ ██   ██ ██   ██ ██ ██      ██    ██
  ██   ███ ██████  ███████ ██████  ███████ ██ ██      ██    ██
  ██    ██ ██   ██ ██   ██ ██      ██   ██ ██ ██      ██    ██
   ██████  ██   ██ ██   ██ ██      ██   ██ ██  ██████  ██████
                         graph · gap · plan
```

---

## Home

Left: the graph glyph, alive. Before the first build it drifts on its own. After a build its
density follows the real node count, and nodes with open gaps blink amber.
Right: the pipeline, one state word per row, then a "Next" panel. The rows are a selectable list:
`↑`/`↓` (or `k`/`j`) move the `▸` and the highlight, `enter` (or a click) opens the row's screen:
Stack, Sources, Graph, Agent; Gaps and Plan open Agent with their sentence highlighted. It starts on
the recommended step's row. That row keeps `NEXT` (amber, when it has no state yet) wherever the
selection goes; later rows stay `—`; an agent that is not connected shows `NOT CONNECTED`.
`enter` never starts work: build, plan, copy and start have their own keys, shown after the Next
sentence and in the footer only while that action is the recommended one.

```
┌ graphico ─ acme-checkout ─────────────────────────────── ~/work/acme ┐
│                                │                                     │
│        ●──●                    │     Stack      RUNNING              │
│       ╱ ╲  ╲    ●              │   ▸ Sources    NEXT                 │
│      ●   ●──●──╱               │     Graph      —                    │
│       ╲ ╱   ╲                  │     Gaps       —                    │
│        ●     ◉  ← open gap     │     Plan       —                    │
│                                │     Agent      CONNECTED            │
│                                │  ─────────────────────────────────  │
│                                │  Add the documents Graphico should  │
│                                │  read: specs, notes, designs.     f│
├────────────────────────────────┴─────────────────────────────────────┤
│ s stack f sources g graph m agent i integrations , settings ⏎ open   │
└──────────────────────────────────────────────────────────────────────┘
```

Next step, first match wins (`next_step` in `tui/home.py`), and the key shown with it:

| State | Sentence | Key |
|---|---|---|
| stack not running | Start the stack. | `u` start screen |
| no project, or the bound one was deleted | Link this folder to a project. (deleted: "This folder's project no longer exists. Link it to a project.") | `f` wizard, project step |
| no sources | Add the documents Graphico should read... | `f` Sources |
| files still parsing | Reading your files: N of M. | `f` Sources |
| graph not built or failed | Build the graph from your N files. | `b` start build |
| graph building | Building the graph. This takes a few minutes. | `g` Graph |
| agent not connected | Connect your agent so it can answer gaps. | `m` Agent |
| gaps open | Open your agent and say "answer gaps". | `c` copy the prompt |
| no plan | Generate the implementation plan. | `p` start plan |
| plan done | Ask your agent what to build first, or export the plan to Jira or Linear (i). | `i` Integrations |

A folder whose `.specflow/config.json` names a deleted project is treated as unbound: the title drops
the old name and the wizard opens on the project step, which overwrites the file.

---

## Setup wizard (first run; later via palette "Setup")

Five steps, top bar shows where you are. Each step re-checks when you come back.

### 3a. Check

```
┌ setup ─ ● check ─ ○ keys ─ ○ start ─ ○ agent ─ ○ project ────────────┐
│                                                                      │
│   ✔ Docker 28.1                                                      │
│   ✔ Docker running                                                   │
│   ✔ Compose 2.39                                                     │
│   ✘ Docker memory 4 GB   → raise to 8 GB: Docker Desktop ▸ Resources │
│   ✔ Ports 5433 8000 8002 free                                        │
│   ✔ Disk 41 GB free                                                  │
│   ○ Claude Code          optional                                    │
│                                                                      │
├──────────────────────────────────────────────────────────────────────┤
│ r recheck  enter next                                     esc back   │
└──────────────────────────────────────────────────────────────────────┘
```

### 3b. Keys

Only what the graph build needs. Generated secrets (DB passwords, signing key) are made
silently. Values are masked; a blank field keeps the stored value.

```
┌ setup ─ ✔ check ─ ● keys ─ ○ start ─ ○ agent ─ ○ project ────────────┐
│                                                                      │
│   LLM gateway URL   [ https://openrouter.ai/api                    ] │
│   API key           [ ••••••••••••••••••••••••sk3f                 ] │
│   Model             [ anthropic/claude-sonnet-4.5           ▾      ] │
│   Small model       [ anthropic/claude-haiku-4.5            ▾      ] │
│   Embedding model   [ openai/text-embedding-3-small         ▾      ] │
│                                                                      │
│   ✔ gateway answered, 3 models found                                 │
│                                                                      │
├──────────────────────────────────────────────────────────────────────┤
│ t test  enter next                                        esc back   │
└──────────────────────────────────────────────────────────────────────┘
```

### 3c. Start

First start pulls or builds images; the slow part gets a progress bar and a tail of the log.

```
┌ setup ─ ✔ check ─ ✔ keys ─ ● start ─ ○ agent ─ ○ project ────────────┐
│                                                                      │
│   postgres   READY                                                   │
│   issuer     READY                                                   │
│   api        PULLING   ▰▰▰▰▰▰▱▱▱▱ 1.9 / 3.1 GB                       │
│   mcp        WAITING                                                 │
│                                                                      │
│   ┊ api  Pulling fs layer 7f3a…                                      │
│   ┊ api  Downloading 1.92GB/3.1GB                                    │
│                                                                      │
├──────────────────────────────────────────────────────────────────────┤
│ l full log                                                esc back   │
└──────────────────────────────────────────────────────────────────────┘
```

### 3d. Agent

Detected clients are listed; `enter` connects one. The snippet is for anything not listed.

```
┌ setup ─ ✔ check ─ ✔ keys ─ ✔ start ─ ● agent ─ ○ project ────────────┐
│                                                                      │
│ ▸ Claude Code    FOUND                                               │
│   Codex          FOUND                                               │
│   Gemini CLI     MISSING                                             │
│   Other          snippet                                             │
│                                                                      │
│   claude mcp add-json graphico '{"type":"http",                      │
│     "url":"http://localhost:8002/mcp",                               │
│     "headersHelper":"graphico token --headers"}'                     │
│                                                                      │
├──────────────────────────────────────────────────────────────────────┤
│ enter connect  c copy  s skip                             esc back   │
└──────────────────────────────────────────────────────────────────────┘
```

### 3e. Project

Binds the current folder to a project (writes `.specflow/config.json`, the file the agent
reads too).

```
┌ setup ─ ✔ check ─ ✔ keys ─ ✔ start ─ ✔ agent ─ ● project ────────────┐
│                                                                      │
│   Folder   ~/work/acme                                               │
│                                                                      │
│ ▸ New project   [ acme-checkout                                    ] │
│   Existing      payments-v2                                          │
│                 onboarding                                           │
│                                                                      │
├──────────────────────────────────────────────────────────────────────┤
│ enter done                                                esc back   │
└──────────────────────────────────────────────────────────────────────┘
```

---

## Stack

```
┌ stack ───────────────────────────────────────────────────────────────┐
│ ▸ postgres   RUNNING                                                 │
│   issuer     RUNNING                                                 │
│   api        RUNNING                                                 │
│   mcp        RUNNING                                                 │
├──────────────────────────────────────────────────────────────────────┤
│ ┊ api  POST /api/v1/projects/7/graph_build 202                       │
│ ┊ api  parse: spec-v3.pdf done (198 pages, 41 s)                     │
│ ┊ api  graph: extracting 3/12                                        │
├──────────────────────────────────────────────────────────────────────┤
│ r restart  x stop all  u update images  / filter log      esc back   │
└──────────────────────────────────────────────────────────────────────┘
```

`enter` on a service shows its port, image tag, uptime and full log.

---

## Sources

One tree of the current folder. Colour is the state: white can be added, green parsed, amber queued or
parsing, red failed, dim unsupported. `space` on a folder selects everything in it that can be added.

```
┌ sources ─────────────────────────────────────────────────────────────┐
│ ▾ materials/  1                                                      │
│     ☑ checkout-flow.drawio                                           │
│     meeting-0412.md                                                  │
│     broken.pdf                                                       │
│ ▸ src/                                                               │
│   spec-v3.pdf                                                        │
│ broken.pdf  scanned pages, no text layer                             │
│ 2 parsed · 1 parsing · 1 failed · 2 to add                           │
├──────────────────────────────────────────────────────────────────────┤
│ space select  a add  enter details  d remove  r refresh   esc back   │
└──────────────────────────────────────────────────────────────────────┘
```

Agent path, same thing: `graphico add materials/` from Bash.

---

## Graph

Opens from Home's Graph row. The build's stages and counts; when the last build failed (or skipped
parts), why and what to do; below, the api's own log for this project with local timestamps. No graph
browsing here; that is the agent's job through MCP.

```
┌ graph ───────────────────────────────────────────────────────────────┐
│   ✔ parse                                                            │
│   ✘ build                                                            │
│   ○ gaps                                                             │
│   Sources 2     Changes —                                            │
│                                                                      │
│   The LLM gateway did not answer (embedding, openai/text-embedding-  │
│   3-large, 4 attempts).                                              │
│   Fix: Check LLM_GATEWAY_URL and your network or VPN; `graphico      │
│   doctor` tests it.                                                  │
│   llm_unreachable · InfrastructureUnavailableError                   │
├──────────────────────────────────────────────────────────────────────┤
│ 20:13:26  Build requested, 2 documents                               │
│ 20:13:27  LLM call retried (embedding, attempt 1, connection), ...   │
│ 20:13:37  Build failed: llm_unreachable                  (amber)     │
├──────────────────────────────────────────────────────────────────────┤
│ b rebuild  c copy error  l api log                        esc back   │
└──────────────────────────────────────────────────────────────────────┘
```

- The log is `activity.parse_lines` over the api container's last 3000 lines: lines with this
  project's id plus lines sharing a request id with them (model retries). Newest at the bottom;
  warnings amber, errors red. It refreshes every 2 s while a build runs and stops when the screen
  is hidden. `l` opens the full api log.
- The panel text comes from `activity.explain(error_code, fields)`: one sentence and one fix per
  known build error code, details (model, call class, attempts) from the `api.graph_build.failed`
  log line. An unknown code shows the code and its error type. `c` copies the panel.
- `graphico build --wait` prints the same lines as they appear and, on failure, the sentence and fix.

---

## Settings

All of `.env.local`, grouped. Required first, then optional groups folded.

```
┌ settings ────────────────────────────────────────────────────────────┐
│ ▾ Required                                                           │
│ ▸   LLM gateway URL     https://openrouter.ai/api                    │
│     API key             ••••••••sk3f                                 │
│     Models              sonnet-4.5 · haiku-4.5 · embed-3-small       │
│ ▸ Jira sync             off                                          │
│ ▸ Langfuse              off                                          │
│ ▸ Advanced              ports, concurrency, log level                │
├──────────────────────────────────────────────────────────────────────┤
│ enter edit  e open in $EDITOR  ctrl+s save                esc back   │
└──────────────────────────────────────────────────────────────────────┘
```

---

## Integrations (Home key `i`)

Other tools, reached through the user's agent and its MCPs. One word per row; details on
`enter`. Skills are installed once per folder, for all tools.

```
┌ integrations ────────────────────────────────────────────────────────┐
│ Import                                                               │
│ ▸ Notion          READY                                              │
│   Confluence      READY                                              │
│   Google Drive    NO MCP                                             │
│   GitHub          UNKNOWN                                            │
│ Export plan                                                          │
│   Jira            READY                                              │
│   Linear          NO MCP                                             │
├──────────────────────────────────────────────────────────────────────┤
│ Skills  INSTALLED                                                    │
├──────────────────────────────────────────────────────────────────────┤
│ enter details  r recheck  s reinstall skills              esc back   │
└──────────────────────────────────────────────────────────────────────┘
```

### 8a. Detail, ready

```
┌ integrations ▸ Notion ───────────────────────────────────────────────┐
│                                                                      │
│   Ask your agent:                                                    │
│   "Import the Notion page <link> and its subpages into Graphico"     │
│                                                                      │
│   Files land in  materials/notion/  and are added to the project.    │
│                                                                      │
├──────────────────────────────────────────────────────────────────────┤
│ c copy prompt                                             esc back   │
└──────────────────────────────────────────────────────────────────────┘
```

### 8b. Detail, no MCP

```
┌ integrations ▸ Google Drive ─────────────────────────────────────────┐
│                                                                      │
│   Add the MCP, then restart your agent session:                      │
│   claude mcp add --transport http gdrive <official URL>              │
│                                                                      │
│   Docs  <official setup page>                                        │
│                                                                      │
├──────────────────────────────────────────────────────────────────────┤
│ enter run it  c copy  r recheck                           esc back   │
└──────────────────────────────────────────────────────────────────────┘
```

Export detail (Jira) is the same, with the prompt
`"Export the Graphico plan to Jira project <KEY>"`.

---

## Agent (Home key `m`)

Connect the agent, check the skills, and the sentences to say to it. The connect list is the
same widget as the wizard's agent step. After a connect: one line telling the user to restart
the agent session. `c` copies the highlighted command or sentence; `<link>` and `<KEY>` are
placeholders the user fills in.

```
┌ agent ───────────────────────────────────────────────────────────────┐
│ ▸ Claude Code    FOUND                                               │
│   Codex          MISSING                                             │
│   Other          snippet                                             │
│                                                                      │
│   claude mcp add-json --scope user graphico '{"type": "http", ...}'  │
│   Restart your agent session so it loads the server.                 │
│                                                                      │
│   Skills  INSTALLED                                                  │
│                                                                      │
│   Say to your agent                                                  │
│ ▸ Add materials/ to Graphico                                         │
│   runs graphico add                                                  │
│   Import the Notion page <link> into Graphico                        │
│   graphico-import skill; files land in materials/notion/             │
│   Build the Graphico graph                                           │
│   runs graphico build --wait                                         │
│   Answer the open Graphico gaps                                      │
│   MCP answer_gaps; it asks you for every answer                      │
│   Generate the Graphico plan                                         │
│   runs graphico plan --wait                                          │
│   What should I build first?                                         │
│   MCP list_tasks and get_task_brief                                  │
│   Export the Graphico plan to Jira project <KEY>                     │
│   graphico-export-plan skill                                         │
├──────────────────────────────────────────────────────────────────────┤
│ enter connect  c copy  s skills                           esc back   │
└──────────────────────────────────────────────────────────────────────┘
```

`tab` moves between the connect list and the sentences. `enter` connects on the connect
list; `c` (or `enter`) copies on the sentences. Skills are `INSTALLED` when both
`.claude/skills` and `.agents/skills` have them; `s` installs or refreshes.

---

## Command palette (`ctrl+p`, from anywhere)

```
┌──────────────────────────────────────────────┐
│ > bui                                        │
├──────────────────────────────────────────────┤
│ ▸ Build graph                                │
│   Rebuild graph                              │
│   Generate plan                              │
└──────────────────────────────────────────────┘
```

Also: Setup, Doctor, Start stack, Stop stack, Update images, Agent, Add files,
Switch project, Copy MCP snippet, Open logs.

---

## No TTY (cloud session, agent runs `graphico`)

Plain text, no colors when piped. `--json` on every read command.

```
$ graphico
graphico 0.1.0 · project acme-checkout · ~/work/acme
stack    RUNNING
sources  12 files
graph    BUILDING 61%
gaps     -
plan     -
next: graphico build --wait
```
