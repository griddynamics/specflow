# Box (import)

MCP: https://mcp.box.com (a Box admin must enable Box MCP first).
Add: `claude mcp add --transport http box https://mcp.box.com`, then sign in with `/mcp`. Docs: https://developer.box.com/guides/box-mcp/setup
Download the files asked for as they are (PDF, DOCX, PPTX, XLSX, MD). `source_url` is the Box link, kept in a sidecar `<file>.source.txt`.
