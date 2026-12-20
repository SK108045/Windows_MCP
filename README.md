# Windows Terminal MCP (`windows-terminal-mcp`)

An OAuth 2.1-protected Model Context Protocol (MCP) server that gives **Gemini Enterprise** (and other remote MCP clients) authenticated access to your **local Windows PC terminal (PowerShell, PowerShell 7 `pwsh`, and `cmd.exe`) and filesystem**.

Built on the exact same battle-tested OAuth 2.1 + stateless Streamable HTTP architecture as `Linux_MCP`, adapted natively for Windows (no OpenSSH Server or SFTP required on your PC).

---

## Exposed MCP Tools

| Tool | Purpose |
| --- | --- |
| `get_pc_info` | Hostname, Windows OS/version, current user, admin status, installed shells, and disk usage |
| `win_exec` | Run PowerShell (`powershell` / `pwsh`) or `cmd` commands with UTF-16LE `-EncodedCommand`, forced UTF-8 output, bounded capture, and `taskkill /F /T` process-tree timeout cleanup |
| `win_read_file` | Read a UTF-8 text file (up to `MAX_FILE_BYTES`) |
| `win_write_file` | Atomic UTF-8 text file write (`os.replace`) |
| `win_write_files` | Stage and atomically write up to 50 files in a single tool call |
| `win_list_directory` | List directory entries with type, size, modified time, and Windows hidden-attribute filtering |
| `win_get_file_info` | File/directory metadata (type, size, readonly flag, timestamps) |

---

## Quick Setup Guide (Agent-Ready Checklist)

If an AI coding agent is setting this up on your Windows PC, execute these steps in order:

### 1. Prerequisites
- **Windows 10 / 11** with **Python 3.11+** (`python --version`)
- A public HTTPS hostname pointing to this server (e.g. `https://win-mcp.pawatax.co.ke`) via **either**:
  - **Option A (Reverse SSH Tunnel via your existing VPS + Nginx)** — zero new cloud services
  - **Option B (Cloudflare Tunnel `cloudflared`)** — automatic HTTPS, no VPS needed

### 2. Install & Initialize `.env`
Run from PowerShell in the repository root:
```powershell
.\scripts\setup.ps1 -PublicUrl "https://win-mcp.pawatax.co.ke" -Port 5002
```
What this does:
1. Verifies Python 3.11+ and creates `.venv`.
2. Installs `windows-terminal-mcp` and dev dependencies (`pytest`, `ruff`).
3. Copies `.env.example` to `.env`, sets `MCP_PUBLIC_URL` / `MCP_ALLOWED_HOSTS` / `MCP_PORT`, and generates a random 32-byte `OAUTH_OWNER_PASSWORD`.
4. Runs `pytest` to verify OAuth, config, and filesystem tools pass locally.

> **Optional Sandboxing:** Edit `.env` and set `ALLOWED_ROOTS=C:\Users\<You>\Projects;D:\Code` to restrict file tools and `working_directory` to specific folders. Leave `ALLOWED_ROOTS=` empty for full access under your Windows user account.

### 3. Start the Local MCP Server
```powershell
.\scripts\start-server.ps1
```
Verify locally in another PowerShell window:
```powershell
Invoke-RestMethod http://127.0.0.1:5002/health
# Expected: @{status=ok; service=windows-terminal-mcp}
```

### 4. Expose Over Public HTTPS

#### Option A: Reverse SSH Tunnel via your VPS (`pawatax-prod`) + Nginx
1. Create a DNS `A` record for `win-mcp.pawatax.co.ke` pointing to your VPS IP.
2. On your VPS, install `deploy/nginx-windows-mcp.conf` and issue a Let's Encrypt cert:
   ```bash
   sudo cp deploy/nginx-windows-mcp.conf /etc/nginx/sites-available/windows-mcp-gemini
   sudo ln -s /etc/nginx/sites-available/windows-mcp-gemini /etc/nginx/sites-enabled/
   sudo nginx -t && sudo systemctl reload nginx
   sudo certbot --nginx -d win-mcp.pawatax.co.ke
   ```
3. On your Windows PC, start the reverse tunnel (closing this window immediately takes your PC offline):
   ```powershell
   .\scripts\start-reverse-tunnel.ps1 -RemoteHost <your-vps-ip> -RemoteUser root -RemotePort 5002 -LocalPort 5002
   ```

#### Option B: Cloudflare Tunnel (`cloudflared`)
1. Install `cloudflared` (`winget install --id Cloudflare.cloudflared`).
2. Authenticate and route `win-mcp.pawatax.co.ke` to `http://127.0.0.1:5002`:
   ```powershell
   cloudflared tunnel login
   cloudflared tunnel create win-mcp
   cloudflared tunnel route dns win-mcp win-mcp.pawatax.co.ke
   cloudflared tunnel run --url http://127.0.0.1:5002 win-mcp
   ```

Verify public HTTPS health:
```powershell
Invoke-RestMethod https://win-mcp.pawatax.co.ke/health
```

### 5. Register the OAuth Client for Gemini Enterprise
Run on Windows:
```powershell
.\scripts\register-gemini-client.ps1 -PublicUrl "https://win-mcp.pawatax.co.ke"
```
This calls `POST /register` with:
- `redirect_uris`: `["https://vertexaisearch.cloud.google.com/oauth-redirect"]`
- `token_endpoint_auth_method`: `"client_secret_post"` (required by `mcp` SDK 2.x)

Save the printed `client_id` and `client_secret`.

### 6. Connect in Gemini Admin Console (`gemini.admin.google.com`)
Go to **Connectors / Add MCP server** and configure:
- **Endpoint URL:** `https://win-mcp.pawatax.co.ke/mcp`
- **Client ID:** from Step 5
- **Client secret:** from Step 5
- **Use HTTP basic authentication:** **OFF** (leave unchecked!)
- Click **Verify / Connect** → when redirected to `/oauth/login`, enter your **`OAUTH_OWNER_PASSWORD`** from `.env` (not the client secret).
- Enable the tools (`get_pc_info`, `win_exec`, `win_read_file`, `win_write_file`, `win_write_files`, `win_list_directory`, `win_get_file_info`).

---

## Security Notes
- **Run as a non-Admin Windows user** unless elevation is strictly required.
- **Metadata-only audit logging:** `command_audit.jsonl` records timestamps, SHA-256 command hashes, durations, and exit codes—never raw commands or outputs.
- **Hashed tokens & brute-force lockout:** OAuth tokens and authorization codes are stored as SHA-256 hashes in SQLite (`oauth.sqlite3`). Five wrong passphrases lock `/oauth/login` for 15 minutes.
- **Instant kill switch:** Stop `start-server.ps1` or `start-reverse-tunnel.ps1` anytime to cut off remote access completely.
