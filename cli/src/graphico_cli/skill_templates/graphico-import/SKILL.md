---
name: graphico-import
description: Import pages, issues or files from Notion, Confluence, Jira, Linear, Google Drive, GitHub, Box or Dropbox into the Graphico project, using the user's own MCP for that tool. Use when the user asks to bring content from one of these tools into Graphico.
---

# Import into Graphico

1. Name the tool. Read `references/<tool>.md` (notion, confluence, jira, linear, google-drive, github, box, dropbox) for that tool only.
2. Check the agent has the tool's MCP (list the MCP servers or try one read call). If it is missing, say so, give the `claude mcp add` line from the reference and stop. Never ask for the user's tokens.
3. Fetch only what the user asked for (pages, issues, files).
4. Save under `materials/<tool>/` in the project folder:
   - text content as Markdown, one file per page or issue, with front matter: `source_url: <canonical link>` and `title: <title>`;
   - binary files (PDF, DOCX, PPTX, XLSX) as they are.
5. Run `graphico add materials/<tool>` and report the counts it prints (added, already there, skipped).
6. Offer `graphico build --wait`. Do not build without the user's go-ahead.

Supported types: pdf, docx, pptx, xlsx, html, md, csv, drawio. Do not convert anything else.
