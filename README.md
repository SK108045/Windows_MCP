# Windows Terminal MCP (`windows-terminal-mcp`)

An OAuth 2.1-protected Model Context Protocol (MCP) server that gives **ChatGPT, Gemini Enterprise, and other remote MCP clients** authenticated access to your **local Windows PC terminal, filesystem, desktop, and browser**.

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
- **Windows 10 / 11** with **Python 3.11+** (`python --version`) and **Node.js 20+** (`node --version`) for Playwright browser automation.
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
4. Verifies Node.js 20+ and warms the pinned `@playwright/mcp@0.0.88` npm package.
5. Runs `pytest` to verify OAuth, config, filesystem, process lifecycle, and Playwright bridge policy tests.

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

---

## High-Speed Desktop GUI & Browser Automation (`v0.3.0`)

In addition to terminal and filesystem tools, `windows-terminal-mcp` now includes a persistent
single-threaded STA COM `DesktopWorker` (`src/windows_mcp/desktop_worker.py`) for low-latency
Windows desktop and Brave/Chromium browser automation.

### Desktop GUI, Batching & Browser Tools (15 new tools — 22 total)

| Tool | Purpose |
| --- | --- |
| `win_run_sequence` | Execute up to 40 validated desktop/browser actions locally in **one MCP round trip** (`click`, `double_click`, `right_click`, `type`, `hotkey`, `scroll`, `drag`, `launch_app`, `open_url`, `open_path`, `browser_action`, `wait`, `wait_for_window`, `wait_for_element`, `wait_for_change`, `ui_tree`, `snapshot`, `screenshot`, `verify_window`, `verify_element`) with retries, conditionals, timeouts, active HUD indicator, and user-input preemption |
| `win_snapshot` | Capture active window metadata, cached UIA element refs (`e1..eN`), and a fast `mss` JPEG screenshot in **one call** |
| `win_browser_action` | Brave/Chrome/Edge navigation and accessibility-DOM actions: `find_element`, `wait_for_element`, `click_element`, `fill_element`, `read_page_text`, plus existing tab/navigation and YouTube controls |
| `win_open_url` | Open any URL directly in Brave (default), Chrome, Edge, or system default browser |
| `win_list_windows` | List visible desktop windows (`hwnd`, title, process, bounding rect, active/minimized state) |
| `win_focus_window` | Restore and bring a target window to the foreground |
| `win_ui_tree` | Fast raw `IUIAutomation` + `CacheRequest` tree inspection with short-TTL ref cache (`e1..eN`) and `dom_only=True` browser DOM mode |
| `win_screenshot` | Fast on-demand `mss` JPEG screen/window/region capture with cursor crosshair |
| `win_click` | Click by cached ref (`ref="e5"`), targeted UIA `FindFirst` (`element_name`), native `InvokePattern`, or `(x, y)` coordinates |
| `win_type` | Fast batched Unicode `SendInput` or clipboard-preserving paste with `clear_first` / `press_enter` |
| `win_hotkey` | Press keys or shortcut chords (`['ctrl', 'c']`, `['alt', 'f4']`, etc.) |
| `win_scroll` / `win_drag` | Mouse wheel scrolling and smooth drag-and-drop |
| `win_launch_app` | Launch any desktop `.exe`/`.bat` visibly and wait for its window |
| `win_preview_control` | Start, stop, or check status of the optional on-demand `/preview` MJPEG viewer |

### Fast Browser Accessibility-DOM Actions

The browser tool can query and operate the active page's Windows UI Automation
accessibility tree without screenshots or coordinate guessing:

- find_element: find by accessible name (substring or exact) and role (Button,
  Edit, ComboBox, Hyperlink, TabItem, and other supported UIA roles).
- wait_for_element: poll for a matching page element with a bounded timeout and
  configurable polling interval.
- click_element: re-resolve the live control and retry lookup until timeout; invokes
  it through UIA, falling back to its current accessible bounds when needed.
- fill_element: set Edit values with UIA ValuePattern; Chromium ComboBox inputs click
  fresh accessible bounds, wait for HasKeyboardFocus, then batch Unicode SendInput.
  The live Value property is verified; browser filling does not touch the clipboard.

find_element returns short-lived bN references. A later click/fill re-resolves the
accessible selector against the live page before acting; refs expire after 8 seconds
and are cleared on navigation or mutation. Browser searches are scoped strictly to the
page's Document subtree, never Brave's address bar or toolbar. These are accessible
name/role selectors, not arbitrary CSS selectors or JavaScript execution.

For multi-action flows, put browser_action steps in win_run_sequence so the full
workflow uses one MCP round trip. Supported sequence fields include browser_cmd,
query, control_type, exact_match, ref, text, clear_first, timeout_seconds, and
poll_interval_ms. A typical sequence is: open YouTube; wait for the Search or ask
a question ComboBox; fill it; click the Search Button; wait for a result Hyperlink;
read page text; then optionally close the temporary tab.

### Architecture Highlights
- **Persistent STA COM Worker (`DesktopWorker`):** Initializes `IUIAutomation` once on a dedicated daemon STA thread and uses `IUIAutomationCacheRequest` + targeted `FindFirst` lookups instead of slow recursive wrapper scans.
- **Short-TTL Ref Cache (`e1`, `e2`, ...):** Caches plain element metadata (no stale COM references) for 8 seconds and automatically invalidates on `hwnd`, title, or window-rect changes.
- **Smart Synchronization (`wait_for_change`):** Uses fast 64-bit perceptual difference hashing over `mss` captures so batched sequences react immediately when a dialog or webpage finishes rendering.
- **User Priority & Visible Indicator:** Checks `GetLastInputInfo` + cursor drift between steps so physical user mouse/keyboard input immediately pauses automation, alongside the `(0, 0)` top-left failsafe and a click-through top-right HUD pill while sequences run.
- **Never bypasses UAC:** Windows UAC secure prompts must always be confirmed manually by the user.

### Optional On-Demand Live Preview (`/preview`)
- **Off by default (`ENABLE_LIVE_PREVIEW=false`):** Consumes **0% CPU/GPU** when stopped or when no viewer tab is open, and never saves screen recordings to disk.
- **OAuth / Owner Passphrase Protected:** Open `<MCP_PUBLIC_URL>/preview` in a browser and sign in with `OAUTH_OWNER_PASSWORD` (or send an OAuth `Authorization: Bearer <token>` header).
- **Explicit Start/Stop:** Start or stop streaming via `win_preview_control(action="start"|"stop")` or the **Start / Stop Preview** buttons inside `/preview`. Automatically halts on viewer disconnect or after `PREVIEW_IDLE_TIMEOUT_SECONDS`.
- *(Why MJPEG over HTTPS instead of WebRTC/FFmpeg? Remote MCP clients like Gemini Enterprise consume request/response HTTP tools and cannot ingest WebRTC video tracks, and ngrok free tier does not tunnel UDP media. On-demand MJPEG works over your existing HTTPS tunnel with zero extra native dependencies and zero idle overhead.)*

### Measured Benchmarks (HP ProBook 440 G4 — i5-7300U, Intel HD 620, 8 GB DDR4)
Run locally via `python scripts/benchmark_gui.py --mode after`:

| Benchmark | Before (P50 / P95 / Avg) | After (P50 / P95 / Avg) | Speedup |
| --- | --- | --- | --- |
| UIA Tree Inspection (Fresh) | `451.7 / 2161.3 / 706.4 ms` | `138.6 / 180.9 / 143.9 ms` | **4.9x avg (12x P95)** |
| UIA Tree Inspection (Cached) | `451.7 ms` (uncached) | `0.34 / 0.54 / 0.37 ms` | **>1,300x** |
| Element Click by Cached Ref | `850.3 / 941.7 / 837.2 ms` | `22.7 / 36.2 / 24.7 ms` | **34x** |
| Element Click by Name (Targeted) | `850.3 / 941.7 / 837.2 ms` | `33.6 / 37.0 / 34.3 ms` | **24x** |
| Keyboard Type + Clear | `456.9 / 639.6 / 484.9 ms` | `51.1 / 55.1 / 51.4 ms` | **9.4x** |
| Screenshot (`mss` vs PIL) | `85.6 / 746.2 / 153.4 ms` (6.5 FPS) | `50.1 / 53.1 / 52.3 ms` (19.1 FPS) | **2.9x avg (14x P95)** |
| Continuous MJPEG Burst (30f) | N/A | `20.0 FPS`, `0` dropped, `24.8 KB/f` | Ephemeral, 0% idle |
| 7-Step Workflow (`win_run_sequence`) | `2031.7 ms` local + **7 round trips** | `286.2 ms` local + **1 round trip** | **7.1x local + 7x fewer RTTs** |
| Brave DOM Text Read (`read_page_text`) | Timed out (>120s) | `67 ms` (`doc_found=True`) | Instant DOM access |

### Troubleshooting
- **New tools not showing in Gemini Enterprise:** Open your Windows MCP connector settings in Gemini Enterprise and refresh/enable the newly exposed `win_*` tools.
- **Playwright extension shows a WebSocket error or browser tools time out:** Confirm the Playwright Extension is enabled in the same Brave profile, open the connection approval page, scroll until **Allow** is visible, and approve only the intended tabs. The relay uses IPv4 loopback. Do not repeatedly restart the service while a connection approval is pending; complete the approval first.
- **Playwright sidecar failed during service startup:** Check `%LOCALAPPDATA%\windows-mcp\logs\` for the startup exception. The bridge is started by the ASGI lifespan, so a failed lifespan startup is not retried inside a browser request; correct the startup problem and restart the Windows MCP service once.
- **Hidden Background Mode:** Scheduled Tasks launch windowless via `.venv\Scripts\pythonw.exe scripts\run-hidden.pyw server` (and `ngrok`). Logs live in `%LOCALAPPDATA%\windows-mcp\logs\`.
- **Emergency Stop:** Slam your mouse to the top-left corner `(0, 0)` or move your mouse/press a key during any `win_run_sequence` run to immediately halt automation.


## Browser-Native Automation with Microsoft Playwright MCP (`v0.4.0`)

Windows MCP now includes the official Microsoft Playwright MCP browser engine behind the same authenticated Windows MCP server. Remote clients continue connecting to the existing `/mcp` endpoint; the existing ngrok tunnel still forwards only to `127.0.0.1:5002`. There is no separate public Playwright port and no second authentication system.

### Why use the browser tools?

Use `browser_*` tools for websites and `win_*` tools for desktop-wide control:

- Browser navigation is performed through Playwright's browser-native page and locator APIs rather than Windows keyboard focus, screen coordinates, or repeated screenshots.
- `browser_snapshot` reads the page accessibility tree; `browser_find` searches the snapshot when only a small section is needed.
- `browser_click`, `browser_type`, `browser_fill_form`, `browser_select_option`, and `browser_wait_for` operate on page elements and wait for actionable controls.
- `browser_tabs` manages tabs without keyboard shortcuts.
- `browser_workflow` runs up to 20 browser actions sequentially inside one remote MCP tool call, reducing network round trips and model/tool handoffs.

The browser sidecar starts once during the Windows MCP ASGI application lifespan and remains warm between calls. Its stdio transport is owned by that long-lived lifespan task (not an individual browser request), which keeps AnyIO cancellation scopes and the extension WebSocket relay alive across tool calls. The bridge shuts down with the Windows MCP service.

### Existing Brave profile and sign-in

The recommended setup attaches to your **existing Brave profile and its already-open tabs** through the official Playwright Extension (v0.7.0). The extension is installed in the active Brave profile, so it reuses your existing cookies, sessions, and browser extensions rather than launching a second browser.

Set `PLAYWRIGHT_CDP_ENDPOINT` to an `extension://chrome?executablePath=...` URL pointing at the installed Brave executable. The bridge starts the pinned Playwright MCP sidecar against that profile; it does not launch another browser or copy cookies. On the first connection, Brave opens an approval page where you select which existing tabs the Windows MCP client may control. Scroll the approval page when needed so the **Allow** button is visible, then approve only the tabs you intend to share. Approving with no tabs selected can replace the connection page with a blank tab; that is expected. The client can also open new tabs in the same Brave profile.

The Playwright Extension requests `debugger`, `activeTab`, `tabs`, `tabGroups`, and `storage` permissions, plus access to website pages. Choose only the tabs you want the client to control; you can add more later from the extension's manager. For the local extension relay, the bridge adds `--dns-result-order=ipv4first` to the Playwright Node.js subprocess environment so the relay resolves to IPv4 loopback (`127.0.0.1`) instead of an unreachable IPv6 loopback address.

If the extension is not installed or extension mode is disabled, the bridge can fall back to launching Brave with a separate persistent profile at `%LOCALAPPDATA%\\windows-mcp\\playwright-brave-profile`. That fallback does not reuse the everyday profile.

Direct CDP is also supported with `PLAYWRIGHT_CDP_ENDPOINT=http://127.0.0.1:9222`, but the endpoint must remain localhost-only. Never expose CDP through ngrok or the public internet: it grants full browser control.

### Install / update

Requirements: Windows 10/11, Python 3.11+, and Node.js 20+.

Run the normal setup script from the repository root:

```powershell
.\scripts\setup.ps1 -PublicUrl "https://win-mcp.pawatax.co.ke" -Port 5002
```

The setup verifies Node.js and warms the pinned `@playwright/mcp@0.0.88` npm package. The bridge uses the Python MCP SDK already installed by the project. The first browser use starts the sidecar and launches Brave; subsequent browser calls reuse it.

### Remote browser tools

| Tool | Purpose |
| --- | --- |
| `browser_status` | Check whether the Playwright sidecar is enabled/running and show the Brave profile mode |
| `browser_navigate` / `browser_navigate_back` | Navigate directly to a URL or return to the previous page |
| `browser_snapshot` | Read the current page's accessibility snapshot |
| `browser_find` | Search page snapshot text without returning the whole page |
| `browser_click` / `browser_hover` / `browser_drag` | Interact with page elements |
| `browser_type` / `browser_fill_form` / `browser_select_option` | Fill and submit page fields |
| `browser_wait_for` / `browser_press_key` | Wait for page state or send a page key |
| `browser_tabs` | List, create, select, and close tabs |
| `browser_workflow` | Batch up to 20 approved browser operations in one MCP call |

The remote bridge exposes an explicit safe tool allowlist. It intentionally does **not** expose Playwright MCP's arbitrary-code execution tool (`browser_run_code_unsafe`), JavaScript evaluation, browser file upload/drop tools, or page-provided WebMCP tools. The ordinary Windows terminal tool remains separately available under the existing OAuth permissions.

### Configuration

The following optional settings are documented in `.env.example`:

- `PLAYWRIGHT_MCP_ENABLED=true`
- `PLAYWRIGHT_MCP_PACKAGE=@playwright/mcp@0.0.88`
- `PLAYWRIGHT_BROWSER_EXECUTABLE=` (defaults to the installed Brave executable)
- `PLAYWRIGHT_CDP_ENDPOINT=` (recommended: extension URL for existing Brave; direct CDP must remain localhost-only)
- `PLAYWRIGHT_USER_DATA_DIR=` and `PLAYWRIGHT_OUTPUT_DIR=` (optional persistent directories)

The browser automation tools are served through the same OAuth-protected Streamable HTTP MCP server and existing ngrok tunnel. Keep the server bound to localhost; do not add a second unauthenticated tunnel for Playwright.
