<#
.SYNOPSIS
One-shot Windows setup script for Windows Terminal MCP.
Creates .venv, installs dependencies, initializes .env with a secure OAuth passphrase,
and runs the test suite.
#>
[CmdletBinding()]
param(
    [string]$PublicUrl = "https://win-mcp.pawatax.co.ke",
    [int]$Port = 5002,
    [string]$PythonExe = "python",
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $RepoRoot

Write-Host "==> Checking Python 3.11+..." -ForegroundColor Cyan
$pyVersion = & $PythonExe -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
if ($LASTEXITCODE -ne 0) {
    throw "Python executable '$PythonExe' not found. Install Python 3.11+ and retry."
}
$parts = $pyVersion.Trim().Split(".")
if ([int]$parts[0] -lt 3 -or ([int]$parts[0] -eq 3 -and [int]$parts[1] -lt 11)) {
    throw "Python 3.11+ is required (found $pyVersion)."
}
Write-Host "    Found Python $pyVersion"

Write-Host "==> Checking Node.js 20+ for Playwright MCP..." -ForegroundColor Cyan
$nodeCommand = Get-Command node -ErrorAction SilentlyContinue
if (-not $nodeCommand) {
    throw "Node.js 20+ is required for the browser automation tools. Install the current Node.js LTS release and rerun setup."
}
$nodeVersion = & node -p "process.versions.node"
if ($LASTEXITCODE -ne 0) { throw "Could not read the Node.js version." }
$nodeMajor = [int]($nodeVersion.Split('.')[0])
if ($nodeMajor -lt 20) { throw "Node.js 20+ is required (found $nodeVersion)." }
Write-Host "    Found Node.js $nodeVersion"

Write-Host "==> Warming the pinned Playwright MCP package cache..." -ForegroundColor Cyan
& npx --yes @playwright/mcp@0.0.88 --version
if ($LASTEXITCODE -ne 0) {
    throw "Could not download/verify @playwright/mcp@0.0.88. Check npm registry connectivity and retry."
}

$VenvDir = Join-Path $RepoRoot ".venv"
if (-not (Test-Path $VenvDir)) {
    Write-Host "==> Creating virtual environment at $VenvDir..." -ForegroundColor Cyan
    & $PythonExe -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) { throw "Failed to create virtual environment." }
}

$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
Write-Host "==> Installing windows-terminal-mcp (with dev tools)..." -ForegroundColor Cyan
& $VenvPython -m pip install --upgrade pip
& $VenvPython -m pip install -e ".[dev]"
if ($LASTEXITCODE -ne 0) { throw "pip install failed." }

$EnvPath = Join-Path $RepoRoot ".env"
if (-not (Test-Path $EnvPath)) {
    Write-Host "==> Generating .env from .env.example..." -ForegroundColor Cyan
    $bytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($bytes)
    } finally {
        $rng.Dispose()
    }
    $passphrase = [Convert]::ToBase64String($bytes)

    $publicHost = ([Uri]$PublicUrl).Host
    $content = Get-Content (Join-Path $RepoRoot ".env.example") -Raw
    $content = $content -replace "(?m)^MCP_PORT=.*$", "MCP_PORT=$Port"
    $content = $content -replace "(?m)^MCP_PUBLIC_URL=.*$", "MCP_PUBLIC_URL=$($PublicUrl.TrimEnd('/'))"
    $content = $content -replace "(?m)^MCP_ALLOWED_HOSTS=.*$", "MCP_ALLOWED_HOSTS=$publicHost"
    $content = $content -replace "(?m)^OAUTH_OWNER_PASSWORD=.*$", "OAUTH_OWNER_PASSWORD=$passphrase"

    [System.IO.File]::WriteAllText($EnvPath, $content, (New-Object System.Text.UTF8Encoding $false))
    Write-Host "    Created .env with a generated 32-byte OAUTH_OWNER_PASSWORD." -ForegroundColor Green
    Write-Host "    IMPORTANT: Save OAUTH_OWNER_PASSWORD from .env -- you will enter it on the /oauth/login approval page." -ForegroundColor Yellow
} else {
    Write-Host "==> .env already exists; leaving it untouched." -ForegroundColor DarkGray
}

if (-not $SkipTests) {
    Write-Host "==> Running pytest..." -ForegroundColor Cyan
    & $VenvPython -m pytest
    if ($LASTEXITCODE -ne 0) { throw "Tests failed." }
}

Write-Host ""
Write-Host "Setup complete! Next steps:" -ForegroundColor Green
Write-Host "  1. Start server:   .\scripts\start-server.ps1"
Write-Host "  2. Expose HTTPS:   .\scripts\start-reverse-tunnel.ps1 -RemoteHost <vps>   (or cloudflared)"
Write-Host "  3. Register OAuth: .\scripts\register-gemini-client.ps1 -PublicUrl $PublicUrl"
