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
Home ─▶ Stack │ Sources │ Graph │ Integrations │ Settings   (each: esc ▶ Home)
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
Right: the pipeline. One word per step. The footer shows only the next action.

```
┌ graphico ─ acme-checkout ─────────────────────────────── ~/work/acme ┐
│                                │                                     │
│        ●──●                    │   Stack      RUNNING                │
│       ╱ ╲  ╲    ●              │   Sources    12 FILES               │
│      ●   ●──●──╱               │   Graph      BUILDING  ▰▰▰▰▱▱ 61%    │
│       ╲ ╱   ╲                  │   Gaps       —                      │
│        ●     ◉  ← open gap     │   Plan       —                      │
│                                │                                     │
│                                │   Agent      CONNECTED              │
├────────────────────────────────┴─────────────────────────────────────┤
│ s stack  f sources  g graph  i integrations  , settings   q quit     │
└──────────────────────────────────────────────────────────────────────┘
```

When gaps exist, the Gaps row is the hand-off to the agent:

```
│   Gaps       14 OPEN   → ask your agent: "answer gaps"   c copy      │
│   Plan       READY     p generate                                    │
```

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

Left: files already in the project. Right: the current folder, to add more.
Unsupported files are shown dimmed and can't be selected.

```
┌ sources ─────────────────────────────────────────────────────────────┐
│ In project                     │ ~/work/acme                         │
│ ▸ spec-v3.pdf        PARSED    │   ▾ materials/                      │
│   api-notes.md       PARSED    │     ☑ checkout-flow.drawio          │
│   pricing.xlsx       PARSING   │     ☑ meeting-0412.md               │
│   arch.drawio        QUEUED    │     ☐ legal.docx                    │
│                                │     · logo.svg         unsupported  │
│                                │   ▸ src/                            │
├────────────────────────────────┴─────────────────────────────────────┤
│ space select  a add selected  tab switch pane  d remove   esc back   │
└──────────────────────────────────────────────────────────────────────┘
```

Agent path, same thing: `graphico add materials/` from Bash.

---

## Graph

Opens from Home's Graph row. The build's stages, then counts. No graph browsing here; that is
the agent's job through MCP.

```
┌ graph ───────────────────────────────────────────────────────────────┐
│   ✔ parse                                                            │
│   ✔ extract                                                          │
│   ● link        ▰▰▰▰▰▰▰▱▱▱ 70%                                       │
│   ○ gaps                                                             │
│                                                                      │
│   Nodes  412      Edges  1 088      Gaps  —                          │
├──────────────────────────────────────────────────────────────────────┤
│ b rebuild                                                 esc back   │
└──────────────────────────────────────────────────────────────────────┘
```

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

Also: Setup, Doctor, Start stack, Stop stack, Update images, Connect agent, Add files,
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
