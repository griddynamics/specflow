---
name: graphico
description: Work with the local Graphico project bound to this folder (spec graph, gaps, plan). Use when the user mentions Graphico, the spec graph, gaps, the plan or tasks, or asks to add files, build the graph or start the plan.
---

# Graphico

Graphico turns the project's documents into a graph, finds gaps in it and plans the work. It runs locally.

## Rules

- The folder is bound to a project by `.specflow/config.json`. If it is missing, run `graphico project` and tell the user to run `graphico project new NAME` or `graphico project use ID`.
- Read the graph, gaps, stories and tasks through the `graphico` MCP tools (search_spec, get_node, trace, list_gaps, list_tasks, get_task_brief). Never read the database.
- Send local files with Bash, never through MCP: `graphico add PATH...`. Re-adding a file is a no-op.
- Start work with Bash: `graphico build --wait` (graph), `graphico plan --wait` (plan). Check `graphico status --json` first.
- "Answer gaps": use the MCP prompt `answer_gaps`; ask the user for every answer, never invent one.
- Pull content from Notion, Confluence, Drive, GitHub... with the `graphico-import` skill. Push the plan to Jira or Linear with `graphico-export-plan`.
- If a command fails because the stack is down, tell the user to run `graphico up`.
