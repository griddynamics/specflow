---
name: graphico-export-plan
description: Export the Graphico plan (tasks) as issues in Jira or Linear using the user's own MCP for that tool. Use when the user asks to send, sync or create the plan's tasks in Jira or Linear.
---

# Export the plan

1. Name the target (jira or linear) and read `references/<tool>.md`. If the agent lacks that MCP, say so, give the add line from the reference and stop.
2. Read tasks with the `graphico` MCP tools: `list_tasks`, then `get_task_brief` for each task you export. If there is no plan, tell the user to run `graphico plan --wait`.
3. Confirm the target project or team with the user before creating anything.
4. For each task, search the target for the tag `graphico:<task id>` first. Found: update that issue. Not found: create it. Put the tag in the issue description.
5. Title = task title; description = the brief (goal, acceptance, links) plus the tag line.
6. Report how many issues were created, updated and left alone.
