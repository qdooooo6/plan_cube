# Connecting People and AI

## Web entry
Point the HTTPS reverse proxy root to this service (it listens on `127.0.0.1:8000` by default). Use the administrator or staff account created during deployment to sign in.

## MCP connection
- Endpoint: `https://your-domain/mcp` (local validation may use `http://127.0.0.1:8000/mcp` on loopback only).
- Transport: Streamable HTTP with a Bearer credential. Generate machine credentials from the server through the admin bootstrap command; they are displayed once and must not be written to Git or public logs.
- On first connection call `read_work_guide`, then start with `list_my_workstations → list_my_tasks → get_task`.

Example client configuration (replace the domain and token with your own values):

```json
{
  "mcpServers": {
    "plan-cube-community": {
      "type": "streamable-http",
      "url": "https://cube.example.invalid/mcp",
      "headers": { "Authorization": "Bearer <your-machine-credential>" }
    }
  }
}
```

Set the MCP Host/Origin allowlists to your actual HTTPS domain; wildcards are rejected. Local HTTP validation is allowed only on loopback and requires `CUBE_DEV_INSECURE_COOKIE=1`. See `docs/AI-工作指南.md` (Chinese work guide, also returned by the `read_work_guide` MCP tool) for the complete tool workflow.
