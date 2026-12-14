# Jira (export)

MCP: Atlassian Rovo, https://mcp.atlassian.com/v2/mcp
Add: `claude mcp add --transport http atlassian https://mcp.atlassian.com/v2/mcp`, then sign in with `/mcp`.
Search with JQL: `description ~ "graphico:<task id>"`. Create issues in the Jira project the user confirms; issue type Task unless told otherwise. Link a task to its story as the epic or parent when the story already exists in Jira.
