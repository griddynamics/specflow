# Google Drive (import)

MCP: https://drivemcp.googleapis.com/mcp/v1 (needs the user's own Google Cloud OAuth client).
Add: `claude mcp add --transport http --client-id <OAUTH_CLIENT_ID> --client-secret google-drive https://drivemcp.googleapis.com/mcp/v1`. Docs: https://developers.google.com/workspace/drive/api/guides/configure-mcp-server
Export Docs as Markdown or text, Sheets as CSV, and download PDF, DOCX, PPTX, XLSX unchanged. `source_url` is the Drive link.
