Three files with one line each:

| File | Content |
| --- | --- |
| `abs_token` | API key of Audiobookshelf (Settings, API Keys). The key of a normal user is enough. |
| `crosspoint_password` | Password of your CrossPoint Sync account (the user name goes into `.env`). |
| `mcp_token` | A password for the MCP server that you make up, at least 24 characters: `openssl rand -hex 32`. Not needed with `AUTH_MODE=cloudflare`. |

Everything here except this README is ignored by git. The `fixperms` service copies the files to `secrets/run/`, readable only for the sync container. After changing one, run `docker compose up -d --force-recreate fixperms sync`.
