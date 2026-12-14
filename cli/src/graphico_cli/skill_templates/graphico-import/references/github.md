# GitHub (import)

MCP: https://api.githubcopilot.com/mcp/ (needs a personal access token as a bearer header).
Add: `claude mcp add --transport http github https://api.githubcopilot.com/mcp/ --header "Authorization: Bearer <GITHUB_PAT>"`. Docs: https://github.com/github/github-mcp-server
Import READMEs, docs folders, issues and pull request descriptions the user names, as Markdown. `source_url` is the file or issue URL. Do not import source code.
