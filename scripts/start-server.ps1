<#
.SYNOPSIS
Starts the local Windows Terminal MCP server on 127.0.0.1 (using .env).
#>
[CmdletBinding()]
param(
    [ValidateSet("streamable-http", "stdio")]
    [string]$Transport = "streamable-http"
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $RepoRoot

$Exe = Join-Path $RepoRoot ".venv\Scripts\windows-mcp.exe"
if (-not (Test-Path $Exe)) {
    throw "Missing $Exe. Run .\scripts\setup.ps1 first."
}

& $Exe --transport $Transport
